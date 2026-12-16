"""Contract v3 usage example."""
import tempfile
from pathlib import Path

from workflow_engine import WorkflowEngine

with tempfile.TemporaryDirectory() as tmp:
    with WorkflowEngine(str(Path(tmp) / 'workflows.sqlite3'), lease_seconds=60) as engine:
        wf = engine.submit('daily-risk-refresh', {
            'extract': {'payload': {'source': 'synthetic'}, 'compensation': {'drop': 'staging'}},
            'score': {'depends_on': ['extract'], 'input_from': ['extract'], 'tenant_id': 'risk'},
            'publish': {'depends_on': ['score'], 'wait_for_signal': 'approved'},
        }, idempotency_key='risk-2024-05-01', now=100)
        task = engine.claim('worker-a', now=100)
        engine.complete(task.id, 'worker-a', {'rows': 250}, now=101, fencing_token=task.fencing_token)
        score = engine.claim('worker-b', now=101)
        print(score.payload['_inputs'])
        engine.complete(score.id, 'worker-b', {'risk': 0.2}, now=102, fencing_token=score.fencing_token)
        engine.send_signal(wf.id, 'approved', {'by': 'ops'}, now=103)
        print([(t.key, t.status) for t in engine.list_tasks(wf.id)])
        print(engine.replay(wf.id)['workflow'])
