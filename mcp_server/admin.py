from django.contrib import admin

from .models import McpAccessToken


@admin.register(McpAccessToken)
class McpAccessTokenAdmin(admin.ModelAdmin):
    list_display = ('name', 'user', 'prefix', 'can_write', 'created_at', 'last_used_at', 'expires_at')
    list_filter = ('can_write',)
    search_fields = ('name', 'user__username', 'prefix')
    # The key itself is never stored; an administrator can only see a token's label and revoke it.
    readonly_fields = ('user', 'prefix', 'created_at', 'last_used_at')
    exclude = ('key_hash',)

    def has_add_permission(self, request):
        return False
