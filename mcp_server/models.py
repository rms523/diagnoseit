"""Access tokens that let an AI agent read (and optionally change) one user's records over MCP."""

import hashlib
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

TOKEN_PREFIX = 'dit_mcp_'
# How often last_used_at is written, so a busy agent does not write a row on every call.
LAST_USED_RESOLUTION = timedelta(minutes=1)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode('utf-8')).hexdigest()


class McpAccessToken(models.Model):
    """One agent's credential. Only the SHA-256 of the key is stored; the key is shown once, at creation."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='mcp_tokens')
    name = models.CharField(max_length=100)
    key_hash = models.CharField(max_length=64, unique=True, editable=False)
    # The first characters of the key, so the user can tell tokens apart without the key being stored.
    prefix = models.CharField(max_length=24, editable=False)
    # Without it the agent only sees the write tools' absence: they are not listed and cannot be called.
    can_write = models.BooleanField(default=False)
    expires_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'MCP access token'

    def __str__(self):
        return f"{self.name} ({self.prefix}…) for {self.user}"

    @classmethod
    def issue(cls, user, name: str, *, can_write: bool = False, expires_in_days: int | None = None):
        """Create a token and return it with its key, which is not recoverable afterwards."""
        key = TOKEN_PREFIX + secrets.token_urlsafe(32)
        token = cls.objects.create(
            user=user,
            name=name,
            key_hash=hash_key(key),
            prefix=key[:len(TOKEN_PREFIX) + 4],
            can_write=can_write,
            expires_at=timezone.now() + timedelta(days=expires_in_days) if expires_in_days else None,
        )
        return token, key

    @classmethod
    def authenticate(cls, key: str):
        """The live token for this key, or None when it is unknown, expired, or its user is inactive."""
        if not key or not key.startswith(TOKEN_PREFIX):
            return None
        token = cls.objects.select_related('user').filter(key_hash=hash_key(key)).first()
        if token is None or not token.user.is_active or token.is_expired:
            return None
        now = timezone.now()
        if token.last_used_at is None or token.last_used_at < now - LAST_USED_RESOLUTION:
            cls.objects.filter(pk=token.pk).update(last_used_at=now)
            token.last_used_at = now
        return token

    @property
    def is_expired(self) -> bool:
        return self.expires_at is not None and self.expires_at <= timezone.now()
