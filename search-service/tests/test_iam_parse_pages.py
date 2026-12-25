"""The ingestion worker's task role lets it read, write and delete page files.

`worker/parsing/pagefiles.py` stores each split page at
`s3://${DOCUMENTS_S3_BUCKET}/derived/parse-pages/<hash>/p00007.pdf` and the
nightly batch hands OpenRouter a presigned GET on it, so the ingestion worker's
task role needs Get, Put and Delete on that prefix. Without it every page write
403s in the deployed environment while CACHE_DIR/parse-pages hides the bug
locally.

The role is resolved from the `ingestion_worker` task definition rather than
hard-coded: the worker moved off the shared `ecs_task` role onto
`ecs_ingestion_task` (so it can publish SNS alerts), and a test pinned to the
old policy name would keep passing while the worker lost its grant. Actions are
aggregated across every policy attached to that role, because the ingestion
policy splits Get/Put/Delete into separate statements.

Static check, same shape and same limits as test_iam_intake_put.py: IAM is
authoritative only at runtime; this proves the grant exists in the HCL with the
right Action + Resource shape.
"""
import re
from pathlib import Path

ECS_TF = (
    Path(__file__).resolve().parents[2]
    / "terraform"
    / "infrastructure"
    / "ecs.tf"
)

PARSE_PAGES_PREFIX = "derived/parse-pages/*"


def _task_role(task_definition: str) -> str:
    """The `aws_iam_role.<name>` a task definition runs as."""
    text = ECS_TF.read_text()
    m = re.search(
        rf'resource "aws_ecs_task_definition" "{task_definition}"\s*\{{(.*?)\n\}}',
        text,
        re.DOTALL,
    )
    assert m, (
        f"could not locate the `aws_ecs_task_definition \"{task_definition}\"` "
        "block in ecs.tf — did the resource get renamed?"
    )
    role = re.search(r'task_role_arn\s*=\s*aws_iam_role\.(\w+)\.arn', m.group(1))
    assert role, (
        f"`{task_definition}` has no task_role_arn — cannot tell which role "
        "its policies attach to"
    )
    return role.group(1)


def _policy_block_texts(role: str) -> list[str]:
    """The jsonencode bodies of every policy attached to `role`."""
    text = ECS_TF.read_text()
    bodies = []
    for m in re.finditer(
        r'resource "aws_iam_role_policy" "(\w+)"\s*\{(.*?)\n\}',
        text,
        re.DOTALL,
    ):
        name, body = m.groups()
        attached = re.search(r'role\s*=\s*aws_iam_role\.(\w+)\.id', body)
        if not attached or attached.group(1) != role:
            continue
        policy = re.search(r'policy\s*=\s*jsonencode\(\{(.*?)\}\)', body, re.DOTALL)
        assert policy, f"policy {name} has no jsonencode block"
        bodies.append(policy.group(1))
    assert bodies, f"no aws_iam_role_policy attaches to aws_iam_role.{role}"
    return bodies


def _statements(policy_text: str) -> list[dict]:
    """Extract statements as {Sid, Effect, Action, Resource} dicts."""
    try:
        import hcl2  # type: ignore
        import io
        loaded = hcl2.load(io.StringIO('policy = ' + '{' + policy_text + '}'))
        stmts = loaded.get("policy", {}).get("statement", [])
        norm = []
        for s in stmts:
            actions = s.get("action", [])
            if isinstance(actions, str):
                actions = [actions]
            resources = s.get("resource", [])
            if isinstance(resources, str):
                resources = [resources]
            norm.append({
                "Sid": s.get("sid"),
                "Effect": s.get("effect"),
                "Action": actions,
                "Resource": resources,
            })
        return norm
    except ImportError:
        stmts = []
        for sm in re.finditer(
            r'\{\s*Sid\s*=\s*"([^"]*)"\s*Effect\s*=\s*"([^"]*)"\s*'
            r'Action\s*=\s*\[(.*?)\]\s*Resource\s*=\s*(\[.*?\]|"[^"]*")',
            policy_text,
            re.DOTALL,
        ):
            sid, effect, action_body, resource_body = sm.groups()
            if resource_body.startswith("["):
                resources = re.findall(r'"([^"]*)"', resource_body)
            else:
                resources = [resource_body.strip('"')]
            stmts.append({
                "Sid": sid,
                "Effect": effect,
                "Action": re.findall(r'"([^"]*)"', action_body),
                "Resource": resources,
            })
        return stmts


def test_worker_policy_grants_get_put_delete_on_parse_pages():
    role = _task_role("ingestion_worker")
    stmts = [s for body in _policy_block_texts(role) for s in _statements(body)]
    # The ingestion policy splits Get/Put/Delete into separate statements, so
    # aggregate the actions granted on the prefix across all of them.
    granted = {
        action
        for s in stmts
        if s["Effect"] == "Allow"
        and any(r.endswith(PARSE_PAGES_PREFIX) for r in s["Resource"])
        for action in s["Action"]
    }
    missing = {"s3:GetObject", "s3:PutObject", "s3:DeleteObject"} - granted
    assert not missing, (
        f"aws_iam_role.{role} (the ingestion worker's task role) is missing "
        f"{sorted(missing)} on {PARSE_PAGES_PREFIX} — page writes 403 in the "
        "deployed worker. Statements found:\n" + repr(stmts)
    )
