"""User and admin routers for the course bot."""
from .admin import admin_router
from .user import user_router

routers_list = [
    admin_router,
    user_router,
]

__all__ = [
    "routers_list",
]
