import pytest

from app.agents.react import ReactAction, ReactBudget, run_react
from app.domain.models import TripRequirements
from app.tools.adapters import create_amap_tools
from app.tools.base import RunContext
from tests.helpers import FULL_REQ
from tests.test_react_loop import FakeAmap, FakeLLM, poi, runtime


@pytest.mark.parametrize('agent', ['research', 'transport'])
def test_zero_observation_cannot_claim_completion(repo, agent):
    rt = runtime(repo)
    tools = create_amap_tools(FakeAmap([poi()]), lambda: TripRequirements.model_validate(FULL_REQ), trip_id=rt.trip_id)
    result = run_react(llm=FakeLLM([ReactAction(action='finish', status='completed')]), runtime=rt,
        agent=agent, prompt_name=agent+'_react', goal='合成补查', mode='test', tools=tools, hard_constraints={})
    assert result.status == 'evidence_insufficient'
    assert 'observation' in result.stopped_reason


def test_second_run_reuses_observation_and_revoked_evidence_is_not_reused(repo):
    rt = runtime(repo)
    amap = FakeAmap([poi()])
    tools = create_amap_tools(amap, lambda: TripRequirements.model_validate(FULL_REQ), trip_id=rt.trip_id)

    def run(context):
        return run_react(llm=FakeLLM([
            ReactAction(action='call_tool', tool='amap_poi_search', arguments={'keywords':'西湖'}),
            ReactAction(action='finish', status='completed')]), runtime=context, agent='research',
            prompt_name='research_react', goal='补查', mode='test', tools=tools,
            hard_constraints={}, budget=ReactBudget(max_rounds=3))

    first = run(rt)
    repo.create_run('second_react', rt.trip_id, 'real', 'v2')
    second = run(RunContext(repo, rt.trip_id, 'second_react', settings=rt.settings))
    assert first.status == second.status == 'completed'
    assert amap.calls == 1 and second.tool_calls == 0
    assert second.observations[0].queried_at == first.observations[0].queried_at
    ev = next(ev for ev in repo.list_evidence(rt.trip_id) if ev.kind == 'tool_observation')
    ev.payload['source_unavailable'] = True
    repo.save_evidence([ev])
    run(rt)
    assert amap.calls == 2
