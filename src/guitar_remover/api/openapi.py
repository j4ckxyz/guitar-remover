"""OpenAPI description of the agent API, served at /v1/openapi.json."""
from __future__ import annotations

from .. import __version__
from ..audio_io import FORMATS
from ..separator import PARTS
from .jobs import QUALITIES


def _response(text: str, schema: str | None = None) -> dict:
    r: dict = {"description": text}
    if schema:
        r["content"] = {"application/json": {"schema": {"$ref": f"#/components/schemas/{schema}"}}}
    return r


def document() -> dict:
    errors = {
        "401": _response("No valid token", "Error"),
        "403": _response("The token lacks this permission, or the request came from a web page "
                         "or Tailscale Funnel", "Error"),
        "429": _response("Over this client's limits. Wait for Retry-After seconds", "Error"),
        "503": _response("The computer is busy or low on resources. Wait for Retry-After "
                         "seconds", "Error"),
    }
    missing = {"404": _response("No such job, or it isn't yours", "Error")}
    job_id = {"name": "job_id", "in": "path", "required": True,
              "schema": {"type": "string", "pattern": "^job_[0-9a-f]{32}$"}}

    def option(name: str, text: str, default: str, values=None) -> dict:
        schema: dict = {"type": "string", "default": default}
        if values:
            schema["enum"] = list(values)
        return {"name": name, "in": "query", "description": text, "schema": schema}

    part_list = f"Comma-separated: {', '.join(PARTS)}; or 'all' or 'none'."
    s, n = {"type": "string"}, {"type": "number"}
    when = {"type": "string", "format": "date-time", "nullable": True}
    return {
        "openapi": "3.0.3",
        "info": {"title": "Guitar Remover agent API", "version": __version__,
                 "description": "Send a song, get its separated parts. Everything happens on the "
                                "computer that runs the app."},
        "security": [{"token": []}],
        "paths": {
            "/v1/info": {"get": {
                "summary": "What this server can do, its limits and your permissions",
                "responses": {"200": {"description": "OK"}, **errors}}},
            "/v1/jobs": {
                "get": {"summary": "Your jobs, newest first",
                        "responses": {"200": {"description": "OK"}, **errors}},
                "post": {
                    "summary": "Send a song (the file itself is the request body)",
                    "parameters": [
                        option("parts", "Parts to save on their own. " + part_list, "guitar"),
                        option("leave_out", "Parts to take out of the backing track. 'none' for "
                               "no backing track. " + part_list, "guitar"),
                        option("format", "File format", "flac", FORMATS),
                        option("quality", "Speed against quality", "balanced", QUALITIES),
                        option("sample_rate", "'model' (44.1 kHz) or 'source'", "model",
                               ["model", "source"]),
                        option("name", "Name for the results", "Song")],
                    "requestBody": {"required": True, "content": {
                        "application/octet-stream": {"schema": {"type": "string",
                                                                "format": "binary"}}}},
                    "responses": {
                        "202": _response("Queued", "Job"),
                        "200": _response("You already sent this song with these options", "Job"),
                        "400": _response("Bad option, or the file arrived incomplete", "Error"),
                        "411": _response("No Content-Length", "Error"),
                        "413": _response("Too large or too long", "Error"),
                        "415": _response("Not a supported audio file", "Error"), **errors}}},
            "/v1/jobs/{job_id}": {
                "parameters": [job_id],
                "get": {"summary": "Status and progress",
                        "responses": {"200": _response("OK", "Job"), **missing, **errors}},
                "delete": {"summary": "Stop the job if needed, and delete it and its files",
                           "responses": {"204": {"description": "Deleted"}, **missing, **errors}}},
            "/v1/jobs/{job_id}/cancel": {
                "parameters": [job_id],
                "post": {"summary": "Stop a job",
                         "responses": {"202": _response("Stopping", "Job"), **missing, **errors}}},
            "/v1/jobs/{job_id}/files/{file_id}": {
                "parameters": [job_id, {"name": "file_id", "in": "path", "required": True,
                                        "schema": {"type": "string"}}],
                "get": {"summary": "Download one result",
                        "responses": {
                            "200": {"description": "The file. X-Content-SHA256 has its checksum",
                                    "content": {"application/octet-stream": {
                                        "schema": {"type": "string", "format": "binary"}}}},
                            "409": _response("The job isn't done", "Error"),
                            **missing, **errors}}},
        },
        "components": {
            "securitySchemes": {"token": {"type": "http", "scheme": "bearer"}},
            "schemas": {
                "Error": {"type": "object", "properties": {"error": {
                    "type": "object", "properties": {"code": s, "message": s}}}},
                "File": {"type": "object", "properties": {
                    "id": s, "filename": s, "bytes": {"type": "integer"}, "sha256": s, "url": s}},
                "Job": {"type": "object", "properties": {
                    "id": s, "name": s, "stage": s, "progress": {**n, "minimum": 0, "maximum": 1},
                    "status": {**s, "enum": ["queued", "running", "done", "failed", "cancelled"]},
                    "options": {"type": "object"}, "duration_seconds": {**n, "nullable": True},
                    "created_at": when, "started_at": when, "finished_at": when,
                    "expires_at": when, "notes": {"type": "array", "items": s},
                    "error": {"type": "object", "nullable": True,
                              "properties": {"code": s, "message": s}},
                    "files": {"type": "array",
                              "items": {"$ref": "#/components/schemas/File"}}}},
            }},
    }
