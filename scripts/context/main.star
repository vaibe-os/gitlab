def parse(item, body):
    if type(body) != "dict" or "description" not in body or type(body["description"]) not in ("string", "NoneType"):
        return None
    refs = body.get("references")
    if type(refs) != "dict" or refs.get("full") != item["project"] + "#" + item["id"]:
        return None
    if type(body.get("iid")) != "int" or str(body["iid"]) != item["id"]:
        return None
    if not text(body.get("title")) or body.get("state") not in ("opened", "closed"):
        return None
    return {"title": body["title"], "description": body["description"] or "", "status": body["state"]}

def text(x):
    return type(x) == "string" and bool(x.strip())

def main(command, input):
    records = []
    for pos, item in enumerate(input["links"]):
        record = dict(item)
        if "error" not in record:
            response = host("issue", str(pos))
            if "error" in response:
                record["error"] = response["error"]
            else:
                data = parse(item, response["data"])
                if data == None:
                    record["error"] = "invalid_response"
                elif command == "check":
                    record["fields_verified"] = True
                    record["status"] = data["status"]
                else:
                    record["data"] = data
        records.append(record)
    return {"provider": "gitlab", "records": records}
