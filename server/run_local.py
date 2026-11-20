"""启动本地业务版：独立 PostgreSQL、Java 登录入口及 Python Agent。"""
import argparse,os,secrets,subprocess,sys,time,socket
from pathlib import Path
from urllib.parse import quote
import httpx

root=Path(__file__).resolve().parent.parent
parser=argparse.ArgumentParser();parser.add_argument('--offline',action='store_true');parser.add_argument('--init-only',action='store_true');args=parser.parse_args()
config=root/'server/.env.local'
if not config.exists():config.write_text('TRAVEL_DB_PASSWORD='+secrets.token_hex(24)+'\nTRAVEL_INTERNAL_SECRET='+secrets.token_hex(32)+'\n',encoding='utf-8')
env=os.environ.copy();env.update(dict(line.split('=',1) for line in config.read_text(encoding='utf-8').splitlines() if '=' in line and not line.startswith('#')))
metrics_port=int(env.get('TRAVEL_METRICS_PORT','9081'))
if metrics_port in (8081,8011,0) or not -1 <= metrics_port <= 65535:
    raise SystemExit('Use a distinct positive TRAVEL_METRICS_PORT or disable metrics with -1')
for port in (() if args.init_only else (8081,8011,metrics_port)):
    if port==-1:continue
    with socket.socket() as probe:
        try:probe.bind(('127.0.0.1',port))
        except OSError:raise SystemExit(f'Port {port} is occupied; the existing service was left running.')
if not env.get('TRAVEL_REDIS_PASSWORD'):
    env['TRAVEL_REDIS_PASSWORD']=secrets.token_hex(32)
    with config.open('a',encoding='utf-8') as out:out.write('\nTRAVEL_REDIS_PASSWORD='+env['TRAVEL_REDIS_PASSWORD']+'\n')
if not env.get('TRAVEL_RABBITMQ_PASSWORD'):
    env['TRAVEL_RABBITMQ_PASSWORD']=secrets.token_hex(32)
    with config.open('a',encoding='utf-8') as out:out.write('\nTRAVEL_RABBITMQ_PASSWORD='+env['TRAVEL_RABBITMQ_PASSWORD']+'\n')
env['TRAVEL_PLANNING_QUEUE_ENABLED']='true'
worker_count=int(env.get('TRAVEL_PLANNING_WORKERS','2'))
if not 1 <= worker_count <= 8:raise SystemExit('TRAVEL_PLANNING_WORKERS must be between 1 and 8')
env.setdefault('TRAVEL_REDIS_HOST','127.0.0.1');env.setdefault('TRAVEL_REDIS_PORT','56379')
env['TRAVEL_REDIS_URL']=f"redis://:{quote(env['TRAVEL_REDIS_PASSWORD'],safe='')}@{env['TRAVEL_REDIS_HOST']}:{env['TRAVEL_REDIS_PORT']}/2"
env.update(TRAVEL_AUTH_MODE='internal',TRAVEL_SERVER_PORT='8081',PYTHON_AGENT_BASE_URL='http://127.0.0.1:8011',TRAVEL_JDBC_URL='jdbc:postgresql://127.0.0.1:55432/travel',TRAVEL_DB_USER='travel',TRAVEL_FRONTEND_DIR=str(root/'frontend'),TRAVEL_DATA_DIR=str(root/'server/data/agent'))
env.update(TRAVEL_DATABASE_URL=f"postgresql://travel:{quote(env['TRAVEL_DB_PASSWORD'],safe='')}@127.0.0.1:55432/travel",
           TRAVEL_DATABASE_SCHEMA='agent', TRAVEL_CHECKPOINT_SCHEMA='agent_checkpoint')
# Checkpoint DSN follows the same database; never inherit a stale file/other DB.
env['TRAVEL_CHECKPOINT_URL']=env['TRAVEL_DATABASE_URL']
env['TRAVEL_OFFLINE_DEMO']='1' if args.offline else '0'
subprocess.run(['docker','compose','-p','xingjian-business','--env-file',str(config),'-f',str(root/'server/compose.yml'),'up','-d','--wait','--wait-timeout','90'],env=env,check=True)
if args.init_only:
    print('Local PostgreSQL, Redis and RabbitMQ are ready',flush=True)
    raise SystemExit(0)
# Refuse an accidental empty cutover when SQLite data has not been imported.
import psycopg
with psycopg.connect(env['TRAVEL_DATABASE_URL']) as probe:
    ready=probe.execute("SELECT to_regclass('agent.sqlite_imports')").fetchone()[0]
    has_sqlite=(root/'server/data/agent/travel.db').is_file()
    if has_sqlite and (ready is None or not probe.execute('SELECT 1 FROM agent.sqlite_imports LIMIT 1').fetchone()):
        raise SystemExit('Migrate stopped services first: .venv\\Scripts\\python.exe server/migrate_local.py')
jar=root/'server/target/travel-server-0.1.0.jar'
if not jar.exists():raise SystemExit('Build first: cd server; mvn -DskipTests package')
logs=root/'work/business-preview';logs.mkdir(parents=True,exist_ok=True)
children=[];handles=[]
workers=[]
def start_worker(handle):
    return subprocess.Popen([sys.executable,'-m','app.planning_worker'],cwd=root/'backend',env=env,
                            stdout=handle,stderr=subprocess.STDOUT,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
try:
    commands=[([sys.executable,'-c',"from app.main import app; import uvicorn; uvicorn.run(app,host='127.0.0.1',port=8011,log_level='warning')"],root/'backend','python.log'),(['java','-jar',str(jar)],root,'java.log')]
    for command,cwd,name in commands:
        handle=(logs/name).open('w',encoding='utf-8');handles.append(handle)
        children.append(subprocess.Popen(command,cwd=cwd,env=env,stdout=handle,stderr=subprocess.STDOUT,creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0))
    with httpx.Client(trust_env=False,timeout=2) as client:
        for _ in range(120):
            if any(p.poll() is not None for p in children):raise RuntimeError('Service exited; see work/business-preview logs')
            try:
                if client.get('http://127.0.0.1:8081/api/health').status_code==200:break
            except httpx.HTTPError:pass
            time.sleep(.5)
        else:raise RuntimeError('Startup timed out; see work/business-preview logs')
    worker_logs=[]
    for index in range(worker_count):
        handle=(logs/('worker.log' if index==0 else f'worker-{index+1}.log')).open('w',encoding='utf-8')
        handles.append(handle);worker_logs.append(handle)
        workers.append(start_worker(handle))
    print('READY http://127.0.0.1:8081 (register your own account)',flush=True)
    while all(p.poll() is None for p in children):
        time.sleep(2)
        for index,worker in enumerate(workers):
            if worker.poll() is not None:
                print(f'Planning worker {index+1} exited ({worker.returncode}); restarting',flush=True)
                workers[index]=start_worker(worker_logs[index])
finally:
    for child in workers+children:
        if child.poll() is None:
            if os.name=='nt':subprocess.run(['taskkill','/PID',str(child.pid),'/T','/F'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            else:child.terminate()
    for handle in handles:handle.close()
