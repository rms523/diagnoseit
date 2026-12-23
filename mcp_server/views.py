"""The /mcp endpoint agents connect to, and the API the apps use to issue and revoke agent tokens."""

import json
from urllib.parse import urlparse

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.http.request import validate_host
from django.shortcuts import get_object_or_404
from django.views.decorators.csrf import csrf_exempt
from django_ratelimit.core import is_ratelimited
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .models import McpAccessToken
from .protocol import INVALID_REQUEST, PARSE_ERROR, SUPPORTED_VERSIONS, error, handle_message
from .tools import TOOLS, ToolContext

MAX_TOKENS_PER_USER = 20
EXPIRY_CHOICES = (7, 30, 90, 365)
MAX_BODY_BYTES = 1_000_000


def _origin_allowed(request) -> bool:
    """Refuse browser requests from other sites (DNS rebinding); agents send no Origin header."""
    origin = request.headers.get('Origin')
    if not origin:
        return True
    allowed = getattr(settings, 'MCP_ALLOWED_ORIGINS', [])
    if '*' in allowed or origin.rstrip('/') in allowed:
        return True
    host = urlparse(origin).hostname
    return bool(host) and validate_host(host, settings.ALLOWED_HOSTS)


def _unauthorized(message: str) -> JsonResponse:
    response = JsonResponse({'error': message}, status=401)
    response['WWW-Authenticate'] = 'Bearer realm="DiagnoseIt MCP", error="invalid_token"'
    return response


def _bearer(request) -> str:
    scheme, _, key = request.headers.get('Authorization', '').partition(' ')
    return key.strip() if scheme.lower() == 'bearer' else ''


@csrf_exempt
def mcp_endpoint(request):
    """Streamable HTTP MCP transport, stateless: POST a JSON-RPC message, get its reply as JSON."""
    if request.method != 'POST':
        # No server-sent event stream and no sessions to end, which the transport allows a server to refuse.
        response = HttpResponse(status=405)
        response['Allow'] = 'POST'
        return response
    if not _origin_allowed(request):
        return JsonResponse({'error': 'Origin not allowed.'}, status=403)

    token = McpAccessToken.authenticate(_bearer(request))
    if token is None:
        return _unauthorized('Send a DiagnoseIt MCP token as "Authorization: Bearer <token>". Create one under '
                             'Settings, Agent access.')
    request.user = token.user
    if is_ratelimited(request, group='mcp', key=lambda group, req: f'mcp-token:{token.pk}',
                      rate=settings.MCP_RATE_LIMIT, increment=True):
        return JsonResponse({'error': 'Too many requests. Please slow down.'}, status=429)

    version = request.headers.get('MCP-Protocol-Version')
    if version and version not in SUPPORTED_VERSIONS:
        return JsonResponse(error(None, INVALID_REQUEST, f'Unsupported MCP protocol version {version}.'), status=400)
    if len(request.body) > MAX_BODY_BYTES:
        return JsonResponse(error(None, INVALID_REQUEST, 'Request too large.'), status=413)
    try:
        payload = json.loads(request.body or b'')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse(error(None, PARSE_ERROR, 'Parse error'), status=400)

    ctx = ToolContext(user=token.user, can_write=token.can_write)
    if isinstance(payload, list):
        if not payload:
            return JsonResponse(error(None, INVALID_REQUEST, 'Invalid Request'), status=400)
        replies = [reply for message in payload if (reply := handle_message(message, ctx)) is not None]
        return JsonResponse(replies, safe=False) if replies else HttpResponse(status=202)
    reply = handle_message(payload, ctx)
    return JsonResponse(reply) if reply is not None else HttpResponse(status=202)


def _describe(token: McpAccessToken) -> dict:
    return {
        'id': token.id,
        'name': token.name,
        'prefix': token.prefix,
        'can_write': token.can_write,
        'created_at': token.created_at,
        'last_used_at': token.last_used_at,
        'expires_at': token.expires_at,
        'is_expired': token.is_expired,
    }


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def mcp_info(request):
    """Where agents connect and the tools they get, for the Agent access page."""
    return Response({
        'endpoint_path': '/mcp',
        'protocol_versions': list(SUPPORTED_VERSIONS),
        'tools': [
            {'name': item.name, 'title': item.title, 'description': item.description, 'write': item.write,
             'destructive': item.destructive}
            for item in TOOLS.values()
        ],
    })


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def mcp_tokens(request):
    """GET the user's agent tokens; POST {name, can_write, expires_in_days} creates one and returns its key once."""
    tokens = McpAccessToken.objects.filter(user=request.user)
    if request.method == 'GET':
        return Response([_describe(token) for token in tokens])

    data = request.data if isinstance(request.data, dict) else {}
    name = str(data.get('name') or '').strip()
    if not name or len(name) > 100:
        return Response({'name': ['Name the agent this token is for (up to 100 characters).']},
                        status=status.HTTP_400_BAD_REQUEST)
    can_write = data.get('can_write', False)
    if not isinstance(can_write, bool):
        return Response({'can_write': ['Send true or false.']}, status=status.HTTP_400_BAD_REQUEST)
    expires_in_days = data.get('expires_in_days')
    if expires_in_days is not None and expires_in_days not in EXPIRY_CHOICES:
        return Response({'expires_in_days': [f'Choose one of {", ".join(map(str, EXPIRY_CHOICES))}, or null.']},
                        status=status.HTTP_400_BAD_REQUEST)
    if tokens.count() >= MAX_TOKENS_PER_USER:
        return Response({'error': f'You have {MAX_TOKENS_PER_USER} agent tokens. Revoke one first.'},
                        status=status.HTTP_400_BAD_REQUEST)
    token, key = McpAccessToken.issue(request.user, name, can_write=can_write, expires_in_days=expires_in_days)
    return Response({**_describe(token), 'key': key}, status=status.HTTP_201_CREATED)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def mcp_token_detail(request, token_id):
    """Revoke one of the user's agent tokens; the agent using it is refused from its next request."""
    get_object_or_404(McpAccessToken, pk=token_id, user=request.user).delete()
    return Response(status=status.HTTP_204_NO_CONTENT)
