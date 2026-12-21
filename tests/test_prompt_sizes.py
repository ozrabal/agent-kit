import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Byte caps for every prompt and the skill, set at size +10%, rounded up to 100.
# Raising one is a deliberate, visible change: say why in the PR (token use).
CAPS = {
    "agentkit/prompts/answer.md": 300,
    "agentkit/prompts/audit-system.md": 1300,
    "agentkit/prompts/converge-system.md": 1100,
    "agentkit/prompts/fix.md": 300,
    "agentkit/prompts/implement-questions.md": 800,
    "agentkit/prompts/implement.md": 1400,
    "agentkit/prompts/perspective-database.md": 600,
    "agentkit/prompts/perspective-infra.md": 600,
    "agentkit/prompts/perspective-security.md": 600,
    "agentkit/prompts/refine-system.md": 1100,
    "agentkit/prompts/refine.md": 100,
    "agentkit/prompts/retro-system.md": 1500,
    "agentkit/prompts/retro.md": 100,
    "agentkit/prompts/review-system.md": 1800,
    "agentkit/prompts/review.md": 200,
    "agentkit/prompts/plan.md": 600,
    "agentkit/prompts/stage.md": 400,
    "agentkit/prompts/triage-system.md": 700,
    "agentkit/prompts/triage.md": 100,
    "agentkit/prompts/untrusted.md": 500,
    "agentkit/prompts/verify-system.md": 2500,
    "agentkit/prompts/verify.md": 100,
    "skills/agent-kit/SKILL.md": 8700,
}


def sizes():
    files = sorted((ROOT / "agentkit/prompts").glob("*.md")) + [ROOT / "skills/agent-kit/SKILL.md"]
    return {p.relative_to(ROOT).as_posix(): p.stat().st_size for p in files if p.exists()}


def problems(caps, actual):
    """One line per file over its cap, without a cap, or capped but missing."""
    found = []
    for path in sorted(set(caps) | set(actual)):
        if path not in caps:
            found.append(f"{path}: no cap in CAPS")
        elif path not in actual:
            found.append(f"{path}: capped in CAPS but missing")
        elif actual[path] > caps[path]:
            found.append(f"{path}: {actual[path]} bytes, cap {caps[path]}")
    return found


class PromptSizeProblems(unittest.TestCase):
    def test_within_caps_is_fine(self):
        self.assertEqual(problems({"a.md": 100}, {"a.md": 100}), [])

    def test_over_cap_shows_size_and_cap(self):
        self.assertEqual(problems({"a.md": 100}, {"a.md": 101}),
                         ["a.md: 101 bytes, cap 100"])

    def test_file_without_cap(self):
        self.assertEqual(problems({}, {"new.md": 5}), ["new.md: no cap in CAPS"])

    def test_cap_without_file(self):
        self.assertEqual(problems({"gone.md": 100}, {}),
                         ["gone.md: capped in CAPS but missing"])


class PromptSizeCaps(unittest.TestCase):
    def test_prompts_and_skill_within_caps(self):
        found = problems(CAPS, sizes())
        self.assertEqual(found, [], "\n" + "\n".join(found))


if __name__ == "__main__":
    unittest.main()
