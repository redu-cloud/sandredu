"""Request context (oslo.context) that also carries the database transaction scope (oslo.db enginefacade)."""

from __future__ import annotations

from oslo_context import context
from oslo_db.sqlalchemy import enginefacade


# Never sent past the API: the user's Keystone token used to travel in every RPC message, every data path request
# (plain HTTP unless TLS is on) and every notification, which any notification consumer can read (security
# review, finding 8). Nothing behind the API uses it; agents and the conductor act with sandredu's service user.
_NOT_SENT = ("auth_token", "service_token")


@enginefacade.transaction_context_provider
class RequestContext(context.RequestContext):
    def to_policy_values(self):
        values = super().to_policy_values()
        values["project_id"] = self.project_id
        return values

    def to_wire(self) -> dict:
        """The context as RPC, the data path and notifications carry it: to_dict() without tokens."""
        d = self.to_dict()
        for k in _NOT_SENT:
            d.pop(k, None)
        return d


def get_admin_context() -> RequestContext:
    return RequestContext(is_admin=True, roles=["admin"], overwrite=False)


def from_environ(environ) -> RequestContext:
    return RequestContext.from_environ(environ)
