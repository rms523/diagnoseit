"""The MCP protocol (JSON-RPC 2.0) for a stateless server that offers tools only.

Each POST to /mcp carries one message (or, for 2025-03-26 clients, a batch) and gets the replies back as JSON;
there are no sessions and no server-sent events, which the Streamable HTTP transport allows. See
https://modelcontextprotocol.io/specification/2025-06-18/basic/transports.
"""

import json
import logging
from typing import Any

from .schema import ArgumentError, validate
from .tools import ToolContext, ToolError, available_tools, call_tool

logger = logging.getLogger(__name__)

SUPPORTED_VERSIONS = ('2025-06-18', '2025-03-26', '2024-11-05')
LATEST_VERSION = SUPPORTED_VERSIONS[0]
SERVER_INFO = {'name': 'diagnoseit', 'title': 'DiagnoseIt health records', 'version': '1.0.0'}

INSTRUCTIONS = (
    "DiagnoseIt holds one person's health records: lab results parsed from their reports and linked to a lab "
    "test catalog, prescriptions and medicines, symptoms they logged, and earlier AI assessments. Call "
    "get_health_overview first, then list_health_metrics to see every test and get_metric_history for a test's "
    "values over time. Results carry the reference range printed on the report and a status (NORMAL, HIGH, LOW, "
    "ABNORMAL); values were read from documents by a parser and can be wrong, so check surprising ones against "
    "the report (get_report with include_text). This is not medical advice: point anything that matters to a "
    "clinician."
)

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


def error(message_id: Any, code: int, message: str) -> dict:
    return {'jsonrpc': '2.0', 'id': message_id, 'error': {'code': code, 'message': message}}


def _reply(message_id: Any, result: dict) -> dict:
    return {'jsonrpc': '2.0', 'id': message_id, 'result': result}


def _tool_result(data: Any, *, is_error: bool = False) -> dict:
    if is_error:
        return {'content': [{'type': 'text', 'text': str(data)}], 'isError': True}
    result = {'content': [{'type': 'text', 'text': json.dumps(data, ensure_ascii=False)}], 'isError': False}
    if isinstance(data, dict):
        result['structuredContent'] = data
    return result


def _initialize(params: dict) -> dict:
    asked = params.get('protocolVersion')
    return {
        'protocolVersion': asked if asked in SUPPORTED_VERSIONS else LATEST_VERSION,
        'capabilities': {'tools': {'listChanged': False}},
        'serverInfo': SERVER_INFO,
        'instructions': INSTRUCTIONS,
    }


def _call(ctx: ToolContext, params: dict) -> dict:
    name = params.get('name')
    arguments = params.get('arguments')
    arguments = {} if arguments is None else arguments
    if not isinstance(name, str):
        raise ValueError('params.name must be a tool name.')
    tool = next((item for item in available_tools(ctx) if item.name == name), None)
    if tool is None:
        raise LookupError(f'Unknown tool: {name}')
    try:
        validate(arguments, tool.input_schema)
        return _tool_result(call_tool(ctx, name, arguments))
    except (ArgumentError, ToolError) as exc:
        return _tool_result(str(exc), is_error=True)
    except Exception:
        logger.exception('MCP tool %s failed', name)
        return _tool_result('The server could not run this tool. Try again, or with other arguments.', is_error=True)


def handle_message(message: Any, ctx: ToolContext) -> dict | None:
    """The reply to one JSON-RPC message, or None for notifications and for responses the client sends."""
    if not isinstance(message, dict) or message.get('jsonrpc') != '2.0':
        return error(message.get('id') if isinstance(message, dict) else None, INVALID_REQUEST, 'Invalid Request')
    if 'method' not in message:
        # A client's answer to a server request; this server makes none.
        return None if ('result' in message or 'error' in message) else error(message.get('id'), INVALID_REQUEST,
                                                                              'Invalid Request')
    method = message['method']
    if 'id' not in message:
        return None  # notifications/initialized, notifications/cancelled: nothing to do for a stateless server
    message_id = message['id']
    params = message.get('params')
    params = {} if params is None else params
    if not isinstance(method, str) or not isinstance(params, dict):
        return error(message_id, INVALID_REQUEST, 'Invalid Request')

    try:
        if method == 'initialize':
            return _reply(message_id, _initialize(params))
        if method == 'ping':
            return _reply(message_id, {})
        if method == 'tools/list':
            return _reply(message_id, {'tools': [item.describe() for item in available_tools(ctx)]})
        if method == 'tools/call':
            return _reply(message_id, _call(ctx, params))
    except (ValueError, LookupError) as exc:
        return error(message_id, INVALID_PARAMS, str(exc))
    except Exception:
        logger.exception('MCP method %s failed', method)
        return error(message_id, INTERNAL_ERROR, 'Internal error')
    return error(message_id, METHOD_NOT_FOUND, f'Method not found: {method}')
