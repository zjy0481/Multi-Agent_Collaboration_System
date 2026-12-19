"""Lead guidance for an existing assignment. Only the next step is required."""

FIELDS = {
    "completed": "Verified work already available, or explicitly none. Do not include private data.",
    "next_step": "What to do next within the current assignment.",
    "expected_result": "The specific file, assertion or review result this one operation should produce.",
    "verification": "One check for that result.",
    "deferred": "Other work explicitly deferred. Existing acceptance criteria still apply.",
}


def parse_plan(args):
    if not isinstance(args, dict) or "next_step" not in args or not args.keys() <= FIELDS.keys():
        return None
    if not all(isinstance(v, str) and 1 <= len(v.strip()) <= 500 for v in args.values()):
        return None
    return {k: v.strip() for k, v in args.items()}
