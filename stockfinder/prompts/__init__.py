"""AI prompts live next to this file: edit them to change what the model is asked, no Python needed.

Chat prompts (.md) hold the system message, a `=== user ===` line, then the user message with the data in XML tags.
A/B testing: the files here are set "a"; a folder (b/, c/, ...) is another set and only holds the files it changes,
everything else falls back to "a". Pick one with `ai.prompt_set` or `--prompts b`."""
import hashlib
from pathlib import Path

DIR = Path(__file__).parent
SPLIT = "\n=== user ===\n"


def path(name, prompts="a"):
    file = name if "." in name else f"{name}.md"
    if prompts != "a":
        if not (prompts.isalnum() and (DIR / prompts).is_dir()):
            raise ValueError(f"unknown prompt set: {prompts!r}")
        if (DIR / prompts / file).exists():
            return DIR / prompts / file
    return DIR / file


def load(name, prompts="a"):
    """str.format template from <name>.md: {placeholders} are filled in by code, literal braces are doubled ({{ }})."""
    return path(name, prompts).read_text().rstrip()


def version(prompts, *names):
    """Short hash of the template text(s) actually used, so edits to a set stay distinguishable in the call log."""
    return hashlib.sha256("".join(load(n, prompts) for n in names).encode()).hexdigest()[:12]


def override(ai_cfg, argv):
    """`--prompts X` beats ai.prompt_set; an unknown set fails at startup, not on the first call."""
    if "--prompts" in argv:
        ai_cfg["prompt_set"] = argv[argv.index("--prompts") + 1]
    path("analysis", ai_cfg.get("prompt_set", "a"))
