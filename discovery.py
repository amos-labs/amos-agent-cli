"""On-demand discovery of task-relevant MCP operations."""
import json
import os
import re

from oauth import load_token, token_file
from services import MCP


def authorized(name, profile):
    return bool(os.environ.get(profile["token_env"], "").strip()) or token_file(name).is_file()


class Discovery:
    def __init__(self, servers, effects=None):
        self.servers = servers
        self.clients = {}
        self.catalogs = {}
        self.operations = {}
        self.read_handles = set()
        self.review_actions = {}
        self.effects = None if effects is None else set(effects)

    def client(self, name):
        if name not in self.clients:
            profile = self.servers[name]
            self.clients[name] = MCP(profile, load_token(name, profile))
        return self.clients[name]

    @property
    def review_handles(self):
        return self.read_handles | self.review_actions.keys()

    def find(self, server, query, *, read_only=False):
        if server not in self.servers:
            raise ValueError("Choose one of: " + ", ".join(self.servers))
        if not query.strip() or len(query) > 800:
            raise ValueError("Provide a short description of the action you need.")
        client = self.client(server)
        profile = self.servers[server]
        read_actions = {}
        if profile.get("discovery") == "amos":
            result = json.loads(client.call("resolve_capabilities", {
                "outcome": query.strip(), "limit": 8, "include_input_schemas": True,
            }))
            if result.get("isError"):
                return json.dumps(result)
            data = result.get("structuredContent")
            if not isinstance(data, dict) or "manifest_id" not in data:
                data = next((json.loads(item["text"]) for item in result.get("content", [])
                             if item.get("type") == "text"), {})
            if "manifest_id" not in data:
                raise ValueError("AMOS did not return a capability manifest.")
            matches = [
                (entry["operation"], entry.get("description", ""), entry.get("input_schema", {}),
                 data["manifest_id"], None, entry.get("effect", "unclassified"))
                for entry in data.get("operations", [])
            ]
        else:
            if server not in self.catalogs:
                self.catalogs[server] = list(client.tools())
            reads = set(profile.get("read_tools", []))
            read_actions = profile.get("read_actions", {})
            if self.effects is None:
                read_actions = {**profile.get("review_read_actions", {}), **read_actions}
            matches = []
            for tool in self.catalogs[server]:
                name = tool["name"]
                reviewed_actions = read_actions.get(name)
                hint = tool.get("annotations", {}).get("readOnlyHint")
                mixed = reviewed_actions or name in profile.get("review_read_actions", {})
                effect = ("mixed" if mixed else "read" if name in reads or hint is True else
                          "write" if hint is False else "unclassified")
                actions = reviewed_actions if self.effects == {"read"} and effect == "mixed" else None
                if actions:
                    effect = "read"
                description = tool.get("description", "")
                schema = tool.get("inputSchema", {})
                if actions:
                    props = schema.get("properties", {})
                    schema = {**schema, "properties": {**props, "action": {"type": "string", "enum": actions}},
                              "required": list(dict.fromkeys([*schema.get("required", []), "action"]))}
                    description = "Read-only actions: " + ", ".join(actions) + ". " + description[:400]
                matches.append((name, description, schema, None, actions, effect))
            terms = set(re.findall(r"[a-z0-9]{3,}", query.lower()))
            def score(item):
                name, description = item[:2]
                return 3 * len(terms.intersection(re.findall(r"[a-z0-9]+", name.lower()))) + len(
                    terms.intersection(re.findall(r"[a-z0-9]+", description.lower())))
            matches.sort(key=score, reverse=True)
        if read_only:
            # A manifest can classify an operation as mixed without offering a read-only action.
            matches = [entry for entry in matches if entry[-1] == "read" or
                       (entry[-1] == "mixed" and entry[0] in read_actions and
                        (self.effects is None or "read" in self.effects))]
        if self.effects is not None:
            matches = [entry for entry in matches if entry[-1] in self.effects]
        cards = []
        for name, description, schema, manifest, actions, effect in matches[:4]:
            handle = f"{server}:{name}"
            self.operations[handle] = (server, name, schema, manifest, actions)
            self.review_actions.pop(handle, None)
            if name in read_actions and (self.effects is None or "read" in self.effects):
                self.review_actions[handle] = tuple(read_actions[name])
            if effect == "read":
                self.read_handles.add(handle)
            else:
                self.read_handles.discard(handle)
            if read_only and handle in self.review_actions:
                schema = self._review_schema(handle)
                effect = "read"
                description = "Available read actions: " + ", ".join(self.review_actions[handle])
            card = {"handle": handle, "tool": name, "effect": effect, "description": description[:500]}
            if len(json.dumps(schema, ensure_ascii=False)) <= 850:
                card["input_schema"] = schema
            else:
                card["input_schema"] = "Use mcp_schema with this handle to get the arguments."
            cards.append(card)
        return json.dumps(cards, ensure_ascii=False) if cards else "No supported tools matched this request."

    def _review_schema(self, handle):
        schema = self.operations[handle][2]
        if handle not in self.review_actions:
            return schema
        props = {**schema.get("properties", {}), "action": {"type": "string", "enum": list(self.review_actions[handle])}}
        return {**schema, "properties": props, "required": list(dict.fromkeys([*schema.get("required", []), "action"]))}

    def schema(self, handle, *, read_only=False):
        if handle not in self.operations:
            raise ValueError("Discover the tool with mcp_find first.")
        if read_only and handle not in self.review_handles:
            raise ValueError("Use mcp_find to discover an available read-only operation.")
        return json.dumps(self._review_schema(handle) if read_only else self.operations[handle][2], ensure_ascii=False)

    def validate_review_read(self, handle, arguments):
        if not isinstance(handle, str) or handle not in self.review_handles:
            raise ValueError("Choose a read-only connector handle. Use mcp_find to discover one for the missing fact.")
        actions = self.review_actions.get(handle)
        if actions and (not isinstance(arguments, dict) or arguments.get("action") not in actions):
            raise ValueError(f"{handle} permits these actions during review: " + ", ".join(actions))

    def invoke(self, handle, arguments, *, read_only=False):
        if read_only:
            self.validate_review_read(handle, arguments)
        if handle not in self.operations or not isinstance(arguments, dict):
            raise ValueError("Use a handle from mcp_find and pass an arguments object.")
        server, name, schema, manifest, actions = self.operations[handle]
        missing = sorted(set(schema.get("required", ())) - arguments.keys())
        if missing:
            raise ValueError(f"{handle} requires: {', '.join(missing)}. Use mcp_schema for this operation.")
        if schema.get("additionalProperties") is False:
            unknown = sorted(arguments.keys() - schema.get("properties", {}).keys())
            if unknown:
                raise ValueError(f"{handle} does not accept: {', '.join(unknown)}.")
        if actions and arguments.get("action") not in actions:
            raise ValueError("This handle permits only these actions: " + ", ".join(actions))
        client = self.client(server)
        if manifest:
            return client.call("execute_capability", {
                "manifest_id": manifest, "operation": name, "arguments": arguments,
            })
        return client.call(name, arguments)
