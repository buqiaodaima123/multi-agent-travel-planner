"""Smoke test and bounded load checks for an isolated offline deployment."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
import math
from pathlib import Path
import ssl
from time import perf_counter, sleep
from urllib.parse import urlsplit
from uuid import uuid4

import httpx


class Stage:
    def __init__(self, url, certificate):
        self.options = dict(base_url=url, verify=ssl.create_default_context(cafile=certificate),
                            trust_env=False, timeout=60)

    def account(self):
        client = httpx.Client(**self.options)
        username = "qa_stage_" + uuid4().hex[:12]
        credentials = {"username": username, "password": uuid4().hex + "!A1"}
        client.headers["X-CSRF-TOKEN"] = self.call(client,"GET","/api/auth/session")["csrfToken"]
        self.call(client,"POST","/api/auth/register",json=credentials)
        self.call(client,"POST","/api/auth/login",json=credentials)
        session = self.call(client,"GET","/api/auth/session")
        assert session["user"] is not None
        client.headers["X-CSRF-TOKEN"] = session["csrfToken"]
        cookie = next(cookie for cookie in client.cookies.jar if cookie.name == "JSESSIONID")
        assert cookie.secure, "JSESSIONID must require HTTPS"
        return client,username

    @staticmethod
    def call(client, method, path, expected=200, **kwargs):
        response=client.request(method,path,**kwargs)
        if response.status_code!=expected:
            raise AssertionError(f"{method} {path}: expected {expected}, got {response.status_code}")
        return response.json()

    def ensure_offline(self, client):
        config=self.call(client,"GET","/api/config")
        if config.get("offline_demo") is not True:
            raise AssertionError("Use an offline deployment for fixture and load checks")

    def fixture(self, client):
        start=date.today()+timedelta(days=20)
        start+=timedelta(days=(4-start.weekday())%7)
        end=start+timedelta(days=2)
        requirements={
            "origin_city":"哈尔滨","destination_city":"杭州","start_date":str(start),"end_date":str(end),
            "duration_days":3,"earliest_departure":f"{start}T06:30","latest_return":f"{end}T22:00",
            "travelers":{"adults":2},"budget":6500,"budget_scope":"total","interests":["自然景观"],"pace":"relaxed",
            "hotel":{"booked":True,"name":"杭州西湖国宾馆","address":"西湖边","total_price":1800,
                     "location":{"name":"杭州西湖国宾馆","lat":30.247,"lon":120.148}},
        }
        result=self.call(client,"POST","/api/trips",json={"requirements":requirements})
        assert result["trip"]["offline_mode"], "Do not load-test a real-data deployment"
        return "/api/trips/"+result["trip"]["id"]

    def submit(self, client, path):
        started=perf_counter()
        task=self.call(client,"POST",path+"/plan",202,headers={"Idempotency-Key":uuid4().hex})["execution"]["task_id"]
        return task, (perf_counter()-started)*1000

    def finish(self, client, path, task):
        deadline=perf_counter()+180
        while perf_counter()<deadline:
            detail=self.call(client,"GET",path+"/tasks/"+task+"/trace")["task"]
            if detail["status"] not in {"queued","running","cancelling"}:
                assert detail["status"]=="awaiting_confirmation",detail["status"]
                return detail
            sleep(1)
        raise AssertionError("Planning did not finish within 180 seconds")

    def check_frontdoor(self):
        with httpx.Client(**self.options) as client:
            assert client.get("/").status_code==200 and client.get("/static/app.js").status_code==200
            assert client.get("/actuator/prometheus").status_code==404
            assert client.get("/internal/agent-runs").status_code==404
            assert client.get("/api/trips").status_code==401
            assert self.call(client,"GET","/api/ready")["status"]=="ready"

    def smoke(self):
        owner,_=self.account()
        guest,name=self.account()
        try:
            self.ensure_offline(owner)
            path=self.fixture(owner)
            task,_=self.submit(owner,path)
            self.finish(owner,path,task)
            draft=self.call(owner,"GET",path)["draft"]
            official=self.call(owner,"POST",path+"/save",json={"target_id":draft["id"],"base_version_id":None})["accepted_version"]
            self.call(guest,"GET",path,403)
            collab=path.replace("/api/trips/","/api/collab/trips/")
            self.call(owner,"POST",collab+"/invites",json={"username":name})
            invitation=self.call(guest,"GET","/api/collab/invites")[0]["id"]
            self.call(guest,"POST",f"/api/collab/invites/{invitation}/accept")
            self.call(guest,"POST",path+"/plan",403)
            proposal=self.call(guest,"POST",collab+"/proposals",json={
                "kind":"itinerary","note":"第二天安排室内活动","scopeDayIndexes":[1],"baseVersionId":official["id"],
            })["id"]
            action=collab+"/proposals/"+proposal
            self.call(owner,"POST",action+"/approve",202)
            deadline=perf_counter()+90
            while perf_counter()<deadline:
                row=next(item for item in self.call(owner,"GET",collab+"/proposals") if item["id"]==proposal)
                if row["status"]!="planning":
                    break
                sleep(.8)
            assert row["status"]=="reviewing",row["status"]
            saved=self.call(owner,"POST",action+"/confirm",json={
                "targetId":row["result"]["target_id"],"baseVersionId":official["id"],
            })["accepted_version"]
            assert saved["version_number"]==official["version_number"]+1
            assert all(saved["days"][day]==official["days"][day] for day in (0,2))
            assert self.call(guest,"GET",path)["accepted_version"]["id"]==saved["id"]
            pdf=owner.post(path+"/export",json={"format":"pdf","target_id":saved["id"]})
            assert pdf.status_code==200 and pdf.content.startswith(b"%PDF") and len(pdf.content)>10000
            print(f"HTTPS smoke passed: isolated accounts, invitation, planning, v2, Chinese PDF ({len(pdf.content)} bytes)",flush=True)
        finally:
            owner.close()
            guest.close()

    def load(self, count, concurrency, duration):
        client,_=self.account()
        try:
            self.ensure_offline(client)
            path=self.fixture(client)
            stop=perf_counter()+duration
            def reads():
                values=[]
                while perf_counter()<stop:
                    started=perf_counter()
                    self.call(client,"GET","/api/auth/session")
                    values.append((perf_counter()-started)*1000)
                    sleep(.06)
                return values
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                samples=[value for batch in pool.map(lambda _:reads(), range(concurrency)) for value in batch]
            report("ordinary authenticated session reads",samples)

            paths=[path]
            paths.extend(self.fixture(client) for _ in range(count-1))
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                tasks=list(pool.map(lambda path:self.submit(client,path),paths))
            report("planning HTTP admission", [elapsed for _,elapsed in tasks])
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                traces=list(pool.map(lambda pair:self.finish(client,pair[0],pair[1][0]),zip(paths,tasks)))
            report("planning queue", [trace["queue_ms"] for trace in traces])
            report("Worker execution", [trace["execution_ms"] for trace in traces])
        finally:
            client.close()


def report(name, values):
    ordered=sorted(values)
    assert ordered
    p95=ordered[math.ceil(.95*len(ordered))-1]
    print(f"{name}: n={len(ordered)}, p95={p95:.0f}ms, max={ordered[-1]:.0f}ms; all responses matched",flush=True)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--url",default="https://127.0.0.1:8443")
    parser.add_argument("--ca",required=True,type=Path)
    parser.add_argument("--load",action="store_true")
    parser.add_argument("--count",type=int,default=4)
    parser.add_argument("--concurrency",type=int,default=4)
    parser.add_argument("--duration",type=int,default=8)
    args=parser.parse_args()
    target=urlsplit(args.url)
    if target.scheme!="https" or target.hostname not in {"127.0.0.1","localhost","::1"}:
        parser.error("Use a local HTTPS staging target, or an SSH tunnel to it")
    if not 1<=args.count<=5 or not 1<=args.concurrency<=5 or not 1<=args.duration<=30:
        parser.error("Use at most five fixture trips, five clients and thirty seconds for the staging check")
    stage=Stage(args.url,str(args.ca))
    stage.check_frontdoor()
    stage.load(args.count,args.concurrency,args.duration) if args.load else stage.smoke()


if __name__=="__main__":
    main()
