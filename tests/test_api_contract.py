"""Public response and error shapes must be advertised to generated web clients."""

from study_route.app import create_app


def test_openapi_describes_project_turns_and_distinct_source_evidence(tmp_path):
    schema = create_app(data_dir=tmp_path).openapi()
    paths = schema["paths"]
    responses = paths["/api/projects/{project_id}/turns"]["post"]["responses"]
    assert responses["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/Turn",
    }
    models = schema["components"]["schemas"]
    fields = models["Turn"]["properties"]
    assert (
        fields["support"]["items"]
        == fields["citations"]["items"]
        == {"$ref": "#/components/schemas/Citation"}
    )
    assert fields["retrieved"]["items"] == {"$ref": "#/components/schemas/Source"}
    assert (
        "in_reply_to" in models["Turn"]["required"]
        and "in_reply_to" in models["Snapshot"]["required"]
    )
    assert "coverage" not in models["Turn"]["required"]
    assert fields["coverage"]["anyOf"] == [
        {"type": "string", "enum": ["full", "partial", "missing"]},
        {"type": "null"},
    ]
    for name in ("help_kind", "status", "reason", "next_action"):
        assert {"type": "null"} in fields[name]["anyOf"]
    assert responses["422"]["content"]["application/json"]["schema"]["$ref"].endswith("/ApiError")


def test_pdf_download_is_documented_as_binary_and_ack_has_no_body(tmp_path):
    paths = create_app(data_dir=tmp_path).openapi()["paths"]
    pdf = paths["/api/projects/{project_id}/materials/{material_id}/versions/{version}/pdf"]
    assert set(pdf["get"]["responses"]["200"]["content"]) == {"application/pdf"}
    receipt = paths["/api/projects/{project_id}/turns/{turn_id}/receipt"]
    assert "content" not in receipt["post"]["responses"]["204"]


def test_quality_and_region_contract_preserves_legacy_page_only_citations(tmp_path):
    schema = create_app(data_dir=tmp_path).openapi()
    base = "/api/projects/{project_id}/materials/{material_id}/versions/{version}"
    responses = schema["paths"][base + "/pages/{page}/region"]["get"]["responses"]
    assert set(responses["200"]["content"]) == {"application/pdf"}
    assert base + "/quality" in schema["paths"]
    models = schema["components"]["schemas"]
    for name in ("Source", "Citation"):
        assert {"box", "parser_version", "kind"} <= models[name]["properties"].keys()
        assert "kind" not in models[name]["required"]
        assert "box" not in models[name]["required"]
        assert "parser_version" not in models[name]["required"]
    for name in ("PageIssue", "QualityReport"):
        assert models[name]["additionalProperties"] is False


def test_task_routes_advertise_strict_selection_and_limits(tmp_path):
    schema = create_app(data_dir=tmp_path).openapi()
    base = "/api/projects/{project_id}/chats/{session_id}/tasks"
    paths = schema["paths"]
    project = "/api/projects/{project_id}"
    for suffix, method in [
        ("/chat-tasks", "get"),
        ("/chat-tasks/{task_id}/commands", "post"),
        ("/chat-history", "get"),
    ]:
        parameters = paths[project + suffix][method]["parameters"]
        (sid,) = [p for p in parameters if p["name"] == "session_id"]
        assert sid["in"] == "query" and sid["required"]
    for endpoint, method, result in [
        (project + "/chat-tasks", "get", "TaskList"),
        (project + "/chat-tasks/{task_id}/commands", "post", "TaskView"),
        (base, "get", "TaskList"),
        (base + "/{task_id}/commands", "post", "TaskView"),
    ]:
        response = paths[endpoint][method]["responses"]["200"]
        assert response["content"]["application/json"]["schema"]["$ref"].endswith("/" + result)
    models = schema["components"]["schemas"]
    for name in ("TaskCommand", "TaskSelection", "TaskLimits"):
        assert models[name]["additionalProperties"] is False
    assert {"scope_diff", "budget", "allowed", "current_turn_id", "revision"} <= models["TaskView"][
        "properties"
    ].keys()
    for name in ("RunPage", "ChatReceipt"):
        assert "task_id" in models[name]["properties"] and "task_id" not in models[name]["required"]
