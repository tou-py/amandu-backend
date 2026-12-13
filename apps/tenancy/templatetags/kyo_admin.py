from django import template
from django.utils import timezone

from apps.tenancy import overview

register = template.Library()


@register.inclusion_tag('admin/kyo/overview.html', takes_context=True)
def kyo_overview(context):
    """The admin home's first answer: who to collect from, and how the month goes."""
    perms = context['perms']
    allowed = 'tenancy.view_tenant' in perms and 'tenancy.view_kyopayment' in perms
    return {'overview': overview.home(timezone.localdate()) if allowed else None, 'perms': perms}
