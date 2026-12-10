"""The `ecs_task_s3` policy lets the worker read, write and delete page files.

`worker/parsing/pagefiles.py` stores each split page at
`s3://${DOCUMENTS_S3_BUCKET}/derived/parse-pages/<hash>/p00007.pdf` and the
nightly batch hands OpenRouter a presigned GET on it, so the ingestion worker's
task role (`aws_iam_role.ecs_task`, shared by all three task definitions) needs
Get, Put and Delete on that prefix. Without it every page write 403s in the
deployed environment while CACHE_DIR/parse-pages hides the bug locally.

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


def _policy_block_text() -> str:
    """Return the raw text of the `aws_iam_role_policy "ecs_task_s3"` block."""
    text = ECS_TF.read_text()
    m = re.search(
        r'resource "aws_iam_role_policy" "ecs_task_s3"\s*\{.*?policy\s*=\s*jsonencode\(\{(.*?)\}\)\s*\}',
        text,
        re.DOTALL,
    )
    assert m, (
        "could not locate the `aws_iam_role_policy \"ecs_task_s3\"` "
        "jsonencode block in ecs.tf — did the resource get renamed?"
    )
    return m.group(1)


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
    stmts = _statements(_policy_block_text())
    granted = [
        s for s in stmts
        if s["Effect"] == "Allow"
        and {"s3:GetObject", "s3:PutObject", "s3:DeleteObject"}.issubset(set(s["Action"]))
        and any(r.endswith(PARSE_PAGES_PREFIX) for r in s["Resource"])
    ]
    assert granted, (
        "No Allow statement grants s3:GetObject + s3:PutObject + s3:DeleteObject "
        f"on {PARSE_PAGES_PREFIX} — page writes 403 in the deployed worker. "
        "Statements found:\n" + repr(stmts)
    )
