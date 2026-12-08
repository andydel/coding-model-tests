import json

from .providers import ProviderError, Reply, metrics


def submission(root, scenario):
    code = (root / "starter/app/main.py").read_text()
    reference = (root / "grading/reference.py").read_text()
    if scenario == "broken_tie":
        reference = reference.replace("created_at DESC, id DESC LIMIT", "created_at DESC LIMIT")
        reference = reference.replace("created_at DESC, page.id DESC", "created_at DESC")
        reference = reference.replace("FROM orders WHERE", "FROM orders NOT INDEXED WHERE")
    if scenario == "broken_join":
        reference = reference.replace(
            "SELECT id, status, created_at FROM orders WHERE",
            "SELECT orders.id, status, created_at FROM orders "
            "LEFT JOIN order_items AS j ON j.order_id = orders.id WHERE",
        ).replace("(created_at, id) <", "(created_at, orders.id) <").replace(
            "created_at DESC, id DESC LIMIT", "created_at DESC, orders.id DESC LIMIT"
        )
    return code + "\n\n" + reference


class Fake:
    def __init__(self, root, config, exercise, judge):
        self.root = root
        self.scenario = config.get("scenario", "working")
        self.exercise = exercise
        self.judge = judge
        self.index = 0
        self.script = json.loads((root / "fixtures/script.json").read_text())

    def __call__(self, messages, tools, timeout):
        if self.scenario == "timeout":
            raise ProviderError("timeout", True)
        raw = self.script["usage"] if self.scenario != "missing_usage" else {}
        usage = metrics(raw, "input", "output", raw.get("cached"), raw.get("reasoning"))
        if self.judge:
            rubric = json.loads((self.root / "prompts/rubrics.json").read_text())[self.exercise]
            data = {"criteria": [
                {"id": key, "score": self.script["judge_score"],
                 "evidence": "Scripted fixture", "rationale": "Deterministic judge response"}
                for key in rubric
            ]}
            return Reply("invalid" if self.scenario == "invalid_judge" else json.dumps(data),
                         finish="stop", usage=usage)
        if self.exercise == "architecture":
            finish = "length" if self.scenario == "truncated" else "stop"
            return Reply((self.root / "fixtures/architecture.md").read_text(),
                         finish=finish, usage=usage)
        name = self.script["coding"][self.index]
        self.index += 1
        args = {}
        if name == "read_file":
            args = {"path": "app/main.py"}
        elif name == "write_file":
            args = {"path": "app/main.py", "content": submission(self.root, self.scenario)}
        elif name == "submit":
            args = {"summary": "Select orders by keyset before aggregating line items."}
        return Reply(calls=[dict(id=str(self.index), name=name, args=args)],
                     finish="tool_calls", usage=usage)
