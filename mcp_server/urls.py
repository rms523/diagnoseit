from django.urls import path

from . import views

# Mounted at /api/mcp/: token management for the signed-in user. The MCP endpoint itself is /mcp.
urlpatterns = [
    path('', views.mcp_info, name='mcp-info'),
    path('tokens/', views.mcp_tokens, name='mcp-tokens'),
    path('tokens/<int:token_id>/', views.mcp_token_detail, name='mcp-token-detail'),
]
