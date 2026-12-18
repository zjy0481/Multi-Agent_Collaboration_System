"""Keep injected models, the browser server and offline pytest away from operator state."""

from collaboration_runtime import model, search


def isolate_configuration(directory, changes):
    # Each loader imports its own default. A missing file in the isolated
    # directory also leaves the adjacent llm.toml under test control.
    for module in (model, search):
        changes.setattr(module, "PROJECT_ENV", directory / ".env")
    changes.setenv("COLLABORATION_STATE_DIR", str(directory / "state"))
    for key in (
        "COLLABORATION_MODEL_MODE", "COURSE_API_BASE_URL", "COURSE_API_MODEL", "COURSE_API_KEY",
        "COURSE_API_TIMEOUT", "COURSE_MODEL_DECISION_TIMEOUT", "OPENCODE_API_KEY", "DEEPSEEK_API_KEY",
        "COURSE_SEARCH_URL", "COURSE_SEARCH_API_KEY", "EXA_API_KEY", "COLLABORATION_HOST_TOKEN",
        "COLLABORATION_GOAL_TIMEOUT_SECONDS", "COLLABORATION_GIT_TARGETS_DIR", "COLLABORATION_GITHUB_TARGET",
    ):
        changes.delenv(key, raising=False)
