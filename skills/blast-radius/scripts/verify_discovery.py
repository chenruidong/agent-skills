"""Validate this agent's installed discovery entry and its automatic-use trigger."""
import sys
from pathlib import Path

agent, trigger = sys.argv[1:]
directories = {"codex": ".codex/skills", "claude": ".claude/skills", "antigravity": ".gemini/config/skills"}
skill = Path(__file__).resolve().parents[1]
entry = Path.home() / directories[agent] / skill.name
installed = Path.home() / ".agents/skills" / skill.name
if entry.resolve(strict=True) != installed.resolve(strict=True):
    raise SystemExit("Discovery entry points to a different installation")
header, body = (entry / "SKILL.md").read_text(encoding="utf-8").split("---", 2)[1:]
fields = dict(line.split(": ", 1) for line in header.strip().splitlines() if ": " in line and not line.startswith(" "))
if fields.get("name") != skill.name or trigger not in fields.get("description", ""):
    raise SystemExit("Skill name or use trigger missing from discovery metadata")
if "disable-model-invocation" in fields or "## Example" not in body:
    raise SystemExit("Automatic selection disabled or application example missing")
print(f"{agent} can discover {skill.name}. Trigger: {fields['description']}")
