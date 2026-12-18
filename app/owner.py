"""The same owner secret protects the cookbook and all manual maintenance jobs."""

import os
import secrets
from fastapi import Header, HTTPException


def authorize(authorization: str = Header("")):
    expected = os.getenv("KITCHEN_ADMIN_TOKEN", "")
    if len(expected) < 32:
        raise HTTPException(503, "管理员密钥未配置")
    if not secrets.compare_digest(authorization.encode(), ("Bearer " + expected).encode()):
        raise HTTPException(401, "请使用管理员密钥")
