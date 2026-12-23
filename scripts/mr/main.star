def main(command, input):
    if "source_branch" not in input:
        fail("requires a trusted draft request")
    if command == "lookup":
        return host("lookup")
    if command == "discuss":
        return host("discuss")
    draft = {
        "source_branch": input["source_branch"],
        "target_branch": "main",
        "draft": True,
        "assignee": input["assignee"],
        "reviewer": input["reviewer"],
        "description": input["description"],
    }
    if command == "preview":
        return draft
    if command == "create":
        return host("create", json.encode(draft))
    fail("unknown merge request command")
