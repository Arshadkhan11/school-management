"""Platform API. Every changing call goes through platform.services."""

from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from school.models import School, SubscriptionPayment, User

from .authentication import BearerTokenAuthentication
from .models import PlatformAuditEvent
from .permissions import IsPlatformUser
from .services import (
    PlatformError,
    create_school,
    create_school_user,
    mark_paid,
    reactivate_school,
    reset_password,
    set_user_active,
    suspend_school,
    update_school,
)
from .throttling import PlatformThrottle, SensitiveThrottle

_AUTH = [BearerTokenAuthentication]
_PERM = [IsAuthenticated, IsPlatformUser]


def _token_id(request):
    token = getattr(request, "auth", None)
    return getattr(token, "pk", None)


def _fail(exc):
    if isinstance(exc, PermissionDenied):
        return Response({"detail": str(exc) or "You cannot do that."}, status=403)
    if isinstance(exc, PlatformError):
        return Response({"detail": str(exc)}, status=400)
    raise exc


def _school_payload(school):
    return {
        "id": school.pk,
        "name": school.name,
        "slug": school.slug,
        "status": school.status,
        "trial_ends_at": school.trial_ends_at,
        "paid_until": school.paid_until,
        "grace_days": school.grace_days,
        "notes": school.notes,
        "access_state": school.access_state(),
    }


def _user_payload(user, password=None):
    data = {
        "id": user.pk,
        "username": user.username,
        "full_name": user.full_name,
        "role": user.role,
        "email": user.email,
        "phone": user.phone,
        "is_active": user.is_active,
        "must_change_password": user.must_change_password,
    }
    if password is not None:
        data["password"] = password
    return data


class SchoolListCreate(APIView):
    authentication_classes = _AUTH
    permission_classes = _PERM
    throttle_classes = [PlatformThrottle]

    def get(self, request):
        rows = [_school_payload(school) for school in School.objects.order_by("name")]
        return Response(rows)

    def post(self, request):
        try:
            result = create_school(
                actor=request.user,
                name=request.data.get("name", ""),
                slug=request.data.get("slug", ""),
                source=PlatformAuditEvent.Source.API,
                token_id=_token_id(request),
            )
        except (PlatformError, PermissionDenied) as exc:
            return _fail(exc)
        body = _school_payload(result["school"])
        body["admin"] = _user_payload(result["user"], result["password"])
        return Response(body, status=201)


class SchoolDetail(APIView):
    authentication_classes = _AUTH
    permission_classes = _PERM
    throttle_classes = [PlatformThrottle]

    def get(self, request, pk):
        return Response(_school_payload(get_object_or_404(School, pk=pk)))

    def patch(self, request, pk):
        school = get_object_or_404(School, pk=pk)
        try:
            school = update_school(
                actor=request.user,
                school=school,
                name=request.data.get("name", school.name),
                notes=request.data.get("notes", school.notes),
                grace_days=request.data.get("grace_days", school.grace_days),
                source=PlatformAuditEvent.Source.API,
                token_id=_token_id(request),
            )
        except (PlatformError, PermissionDenied) as exc:
            return _fail(exc)
        return Response(_school_payload(school))


class SchoolAction(APIView):
    authentication_classes = _AUTH
    permission_classes = _PERM
    throttle_classes = [PlatformThrottle]

    action_name = ""

    def post(self, request, pk):
        school = get_object_or_404(School, pk=pk)
        try:
            if self.action_name == "suspend":
                school = suspend_school(
                    actor=request.user,
                    school=school,
                    source=PlatformAuditEvent.Source.API,
                    token_id=_token_id(request),
                )
            else:
                school = reactivate_school(
                    actor=request.user,
                    school=school,
                    source=PlatformAuditEvent.Source.API,
                    token_id=_token_id(request),
                )
        except (PlatformError, PermissionDenied) as exc:
            return _fail(exc)
        return Response(_school_payload(school))


class MarkPaid(APIView):
    authentication_classes = _AUTH
    permission_classes = _PERM
    throttle_classes = [PlatformThrottle, SensitiveThrottle]

    def post(self, request, pk):
        school = get_object_or_404(School, pk=pk)
        try:
            school = mark_paid(
                actor=request.user,
                school=school,
                amount=request.data.get("amount"),
                reference=request.data.get("reference", ""),
                months=request.data.get("months"),
                source=PlatformAuditEvent.Source.API,
                token_id=_token_id(request),
            )
        except (PlatformError, PermissionDenied) as exc:
            return _fail(exc)
        return Response(_school_payload(school))


class PaymentList(APIView):
    authentication_classes = _AUTH
    permission_classes = _PERM
    throttle_classes = [PlatformThrottle]

    def get(self, request, pk):
        school = get_object_or_404(School, pk=pk)
        from school.tenancy import tenant_context

        with tenant_context(school):
            rows = [
                {
                    "id": payment.pk,
                    "amount": str(payment.amount),
                    "paid_on": payment.paid_on,
                    "period_start": payment.period_start,
                    "period_end": payment.period_end,
                    "reference": payment.reference,
                    "recorded_by": payment.recorded_by.username if payment.recorded_by_id else "",
                }
                for payment in SubscriptionPayment.objects.filter(school=school)
            ]
        return Response(rows)


class SchoolUsers(APIView):
    authentication_classes = _AUTH
    permission_classes = _PERM
    throttle_classes = [PlatformThrottle]

    def get(self, request, pk):
        school = get_object_or_404(School, pk=pk)
        users = User.objects.filter(school=school).order_by("role", "username")
        return Response([_user_payload(user) for user in users])

    def get_throttles(self):
        if self.request.method == "POST":
            return [PlatformThrottle(), SensitiveThrottle()]
        return super().get_throttles()

    def post(self, request, pk):
        school = get_object_or_404(School, pk=pk)
        try:
            result = create_school_user(
                actor=request.user,
                school=school,
                role=request.data.get("role", ""),
                full_name=request.data.get("full_name", ""),
                email=request.data.get("email", ""),
                phone=request.data.get("phone", ""),
                source=PlatformAuditEvent.Source.API,
                token_id=_token_id(request),
            )
        except (PlatformError, PermissionDenied) as exc:
            return _fail(exc)
        return Response(_user_payload(result["user"], result["password"]), status=201)


class UserActive(APIView):
    authentication_classes = _AUTH
    permission_classes = _PERM
    throttle_classes = [PlatformThrottle]
    active = True

    def post(self, request, pk):
        user = get_object_or_404(User, pk=pk)
        try:
            user = set_user_active(
                actor=request.user,
                user=user,
                active=self.active,
                source=PlatformAuditEvent.Source.API,
                token_id=_token_id(request),
            )
        except (PlatformError, PermissionDenied) as exc:
            return _fail(exc)
        return Response(_user_payload(user))


class ResetPassword(APIView):
    authentication_classes = _AUTH
    permission_classes = _PERM
    throttle_classes = [PlatformThrottle, SensitiveThrottle]

    def post(self, request, pk):
        user = get_object_or_404(User, pk=pk)
        try:
            password = reset_password(
                actor=request.user,
                user=user,
                source=PlatformAuditEvent.Source.API,
                token_id=_token_id(request),
            )
        except (PlatformError, PermissionDenied) as exc:
            return _fail(exc)
        return Response(_user_payload(user, password))


class AuditList(APIView):
    authentication_classes = _AUTH
    permission_classes = _PERM
    throttle_classes = [PlatformThrottle]

    def get(self, request):
        events = PlatformAuditEvent.objects.select_related("actor", "school")
        school_id = request.query_params.get("school")
        if school_id:
            events = events.filter(school_id=school_id)
        rows = [
            {
                "id": event.pk,
                "action": event.action,
                "actor": event.actor.username if event.actor_id else "",
                "school": event.school.slug if event.school_id else None,
                "source": event.source,
                "token_id": event.token_id,
                "at": event.at,
                "payload": event.payload,
            }
            for event in events[:200]
        ]
        return Response(rows)
