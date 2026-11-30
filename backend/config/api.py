import json
import base64
import binascii
import hmac
import ipaddress
import re
import os
import socket
import urllib.request
from urllib.parse import urlsplit
from datetime import datetime, time, timedelta
from decimal import Decimal
from hashlib import sha1, sha256
from io import BytesIO
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

from django.contrib.auth import authenticate, get_user_model, login as auth_login, logout as auth_logout, update_session_auth_hash
from django.conf import settings
from django.core import signing
from django.core.exceptions import BadRequest
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.db import transaction
from django.db.models import Count, F, Q, Sum, Value
from django.db.models.functions import Concat, Trim
from django.http import FileResponse, Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_http_methods

from apps.accounts.models import AiCaseAssistant, AiKnowledgeDoc, AiSkill, AiUsage, CRMSettings, UserProfile
from apps.audit.models import AuditLog
from apps.calendar_app.models import CalendarEvent
from apps.cases.demo_data import clear_demo_business_data, demo_data_counts
from apps.cases.models import Case, CaseDocument, CaseMember
from apps.clients.models import Client, ClientCommunication
from apps.communications.models import AutomationRule, Campaign, MessageDelivery, MessageTemplate
from apps.communications.providers import provider_status_payload, send_delivery_with_provider, test_provider_channel
from apps.finance.models import Expense, Invoice, Payment, Salary
from apps.tasks.models import Task


def json_response(payload, status=200):
    # CORS headers are applied centrally by ApiCorsMiddleware (origin allow-list).
    return JsonResponse(payload, status=status)


def empty_response(status=204):
    return HttpResponse(status=status)


def file_response(response):
    # CORS is applied centrally by ApiCorsMiddleware (per-origin allow-list). Files are
    # served same-origin to the browser and server-to-server to ONLYOFFICE (no CORS needed),
    # so we must NOT emit the invalid "Allow-Origin: * + Allow-Credentials: true" combo here.
    return response


def parse_body(request):
    if not request.body:
        return {}
    try:
        data = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise BadRequest("Невірний формат запиту: очікується коректний JSON.") from exc
    if not isinstance(data, dict):
        raise BadRequest("Тіло запиту має бути JSON-об'єктом.")
    return data


def is_safe_fetch_url(url):
    """Block SSRF: only http(s) to public hosts. Rejects file://, localhost,
    link-local metadata (169.254.x), and private/reserved ranges."""
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
        infos = socket.getaddrinfo(parts.hostname, port, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, ValueError):
        return False
    if is_configured_onlyoffice_origin(parts):
        return True
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            return False
    return True


ONLYOFFICE_MAX_DOCUMENT_BYTES = 50 * 1024 * 1024  # cap remote fetch to avoid memory-exhaustion DoS


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so the SSRF allow-list (validated on the original URL) cannot be
    bypassed by a public URL that 30x-redirects to an internal/metadata host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_remote_document(url):
    opener = urllib.request.build_opener(_NoRedirectHandler)
    with opener.open(url, timeout=30) as response:
        content = response.read(ONLYOFFICE_MAX_DOCUMENT_BYTES + 1)
    if len(content) > ONLYOFFICE_MAX_DOCUMENT_BYTES:
        raise BadRequest("Файл документа перевищує допустимий розмір.")
    return content


def onlyoffice_jwt_secret():
    return str(onlyoffice_settings().get("jwtSecret") or "").strip()


def onlyoffice_settings():
    config = crm_settings_instance().integration_settings or {}
    onlyoffice = config.get("ONLYOFFICE") if isinstance(config, dict) else {}
    result = {**onlyoffice} if isinstance(onlyoffice, dict) else {}
    document_server_url = normalized_onlyoffice_url(os.environ.get("ONLYOFFICE_DOCUMENT_SERVER_URL"))
    jwt_secret = str(os.environ.get("ONLYOFFICE_JWT_SECRET") or "").strip()
    public_url = deployment_public_url()
    if document_server_url:
        result["documentServerUrl"] = document_server_url
    if jwt_secret:
        result["jwtSecret"] = jwt_secret
    if public_url:
        if not normalized_onlyoffice_url(result.get("serverAccessUrl")) or is_local_resource_url(result.get("serverAccessUrl")):
            result["serverAccessUrl"] = public_url
        if not normalized_onlyoffice_url(result.get("callbackUrl")) or is_local_resource_url(result.get("callbackUrl")):
            result["callbackUrl"] = f"{public_url}/api/documents/{{id}}/onlyoffice/callback/"
    return result


def normalized_onlyoffice_url(value):
    value = str(value or "").strip().rstrip("/")
    return value if value.startswith(("http://", "https://")) else ""


def deployment_public_url():
    explicit_url = normalized_onlyoffice_url(os.environ.get("CRM_PUBLIC_URL"))
    render_url = normalized_onlyoffice_url(os.environ.get("RENDER_EXTERNAL_URL"))
    render_host = str(os.environ.get("RENDER_EXTERNAL_HOSTNAME") or "").strip().strip("/")
    if explicit_url:
        return explicit_url
    if render_url:
        return render_url
    if render_host:
        return f"https://{render_host}"
    return ""


def is_local_resource_url(value):
    try:
        hostname = urlsplit(str(value or "")).hostname or ""
    except ValueError:
        return False
    return hostname.lower() in {"localhost", "127.0.0.1", "0.0.0.0", "host.docker.internal", "host.lima.internal"}


def is_configured_onlyoffice_origin(parts):
    document_server_url = normalized_onlyoffice_url(onlyoffice_settings().get("documentServerUrl"))
    if not document_server_url:
        return False
    try:
        server_parts = urlsplit(document_server_url)
    except ValueError:
        return False
    server_port = server_parts.port or (443 if server_parts.scheme == "https" else 80)
    url_port = parts.port or (443 if parts.scheme == "https" else 80)
    return (
        parts.scheme == server_parts.scheme
        and (parts.hostname or "").lower() == (server_parts.hostname or "").lower()
        and url_port == server_port
    )


def _b64url_decode(segment):
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def _b64url_encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def verify_onlyoffice_jwt(request, body, secret):
    """Verify the ONLYOFFICE callback HS256 JWT (Authorization: Bearer or body "token").
    Returns the trusted claims (the signed callback payload) or None if unverifiable."""
    token = ""
    # ONLYOFFICE sends the JWT in a header (default "Authorization: Bearer", while ONLYOFFICE
    # Docs Cloud uses a custom "AuthorizationJwt" header) and also inside the callback body.
    for header_name in ("Authorization", "AuthorizationJwt"):
        raw = request.headers.get(header_name, "")
        if not raw:
            continue
        token = raw[len("Bearer "):].strip() if raw.startswith("Bearer ") else raw.strip()
        if token:
            break
    if not token:
        token = str(body.get("token") or "").strip()
    if not token or token.count(".") != 2:
        return None
    header_b64, payload_b64, signature_b64 = token.split(".")
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    try:
        expected = hmac.new(secret.encode("utf-8"), signing_input, sha256).digest()
        provided = _b64url_decode(signature_b64)
    except (ValueError, binascii.Error):
        return None
    if not hmac.compare_digest(expected, provided):
        return None
    try:
        claims = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(claims, dict):
        return None
    # ONLYOFFICE header-token wraps callback data under "payload"; body-token is inline.
    inner = claims.get("payload")
    return inner if isinstance(inner, dict) else claims


ONLYOFFICE_CELL_TYPES = {"xls", "xlsx", "xlsm", "xlt", "xltx", "ods", "csv", "fods"}
ONLYOFFICE_SLIDE_TYPES = {"ppt", "pptx", "pps", "ppsx", "pot", "potx", "odp", "fodp"}


def sign_onlyoffice_jwt(payload, secret):
    header = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    body = _b64url_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signing_input = f"{header}.{body}".encode("ascii")
    signature = _b64url_encode(hmac.new(secret.encode("utf-8"), signing_input, sha256).digest())
    return f"{header}.{body}.{signature}"


def onlyoffice_file_type(document):
    name = (document.file.name if document.file else "") or document.title or ""
    ext = os.path.splitext(name)[1].lower().lstrip(".")
    return ext or "docx"


def onlyoffice_document_type(file_type):
    if file_type in ONLYOFFICE_CELL_TYPES:
        return "cell"
    if file_type in ONLYOFFICE_SLIDE_TYPES:
        return "slide"
    if file_type == "pdf":
        return "pdf"
    return "word"


def onlyoffice_document_key(document):
    # Must change whenever the file content changes so the Document Server does not serve a
    # stale cached version. updated_at advances on every save and re-saved files get a suffix.
    stamp = document.updated_at.isoformat() if getattr(document, "updated_at", None) else ""
    raw = f"{document.id}:{document.file.name if document.file else ''}:{stamp}"
    return f"doc{document.id}-{sha1(raw.encode('utf-8')).hexdigest()[:24]}"


def build_onlyoffice_config(request, document, user=None):
    file_type = onlyoffice_file_type(document)
    editable = file_type != "pdf"
    fallback_name = os.path.basename(document.file.name) if document.file else f"{document.title}.{file_type}"
    document_url = onlyoffice_server_resource_url(request, document_file_url(request, document))
    callback_url = onlyoffice_server_resource_url(request, document_callback_url(request, document))
    config = {
        "document": {
            "fileType": file_type,
            "key": onlyoffice_document_key(document),
            "title": document.title or fallback_name,
            "url": document_url,
            "permissions": {"edit": editable, "download": True, "print": True},
        },
        "documentType": onlyoffice_document_type(file_type),
        "editorConfig": {
            "callbackUrl": callback_url,
            "lang": "uk",
            "mode": "edit" if editable else "view",
            "user": {
                "id": str(user.id) if user else "crm",
                "name": (user_name(user) if user else "") or "CRM",
            },
        },
        "height": "100%",
        "width": "100%",
    }
    # Sign the whole config with the shared secret so a JWT-enabled Document Server accepts it.
    # Signing happens server-side only — the secret never reaches the browser.
    secret = onlyoffice_jwt_secret()
    if secret:
        config["token"] = sign_onlyoffice_jwt(config, secret)
    return config


def clean_string_map(source, defaults, max_lengths=None):
    payload = source if isinstance(source, dict) else {}
    max_lengths = max_lengths or {}
    return {
        key: str(payload.get(key, defaults[key]) or "").strip()[:max_lengths.get(key, 255)]
        for key in defaults
    }


def clean_bool_map(source, defaults):
    payload = source if isinstance(source, dict) else {}
    return {
        key: bool(payload.get(key, defaults[key]))
        for key in defaults
    }


def clean_nested_string_map(source, defaults):
    payload = source if isinstance(source, dict) else {}
    result = {}
    for group, fields in defaults.items():
        values = payload.get(group) if isinstance(payload.get(group), dict) else {}
        result[group] = {
            key: str(values.get(key, default) or "").strip()[:500]
            for key, default in fields.items()
        }
    return result


def parse_date(value):
    if not value or value == "-":
        return None
    value = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(value[:10], fmt).date()
        except ValueError:
            continue
    return None


def decimal_value(value):
    try:
        return abs(Decimal(str(value or 0)))
    except (TypeError, ValueError):
        return Decimal("0")


def parse_datetime(value, fallback_time="09:00"):
    if not value or value == "-":
        return None
    value = str(value).strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M", "%Y-%m-%d", "%d.%m.%Y"):
        try:
            parsed = datetime.strptime(value[:16] if " " in fmt else value[:10], fmt)
            if fmt in ("%Y-%m-%d", "%d.%m.%Y"):
                hour, minute = [int(part) for part in fallback_time.split(":")]
                parsed = datetime.combine(parsed.date(), time(hour, minute))
            return timezone.make_aware(parsed, timezone.get_current_timezone()) if timezone.is_naive(parsed) else parsed
        except ValueError:
            continue
    return None


def username_from_name(name):
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", name or "").strip("_").lower()
    if slug:
        return slug[:120]
    digest = sha1((name or "user").encode("utf-8")).hexdigest()[:10]
    return f"crm_{digest}"


def is_placeholder_user(user):
    """A stand-in auto-created for a name picked in a form: it was never given a way
    to sign in (no password, no email)."""
    return not user.password and not user.email


def users_with_display_name(name):
    wanted = str(name or "").strip()
    if not wanted:
        return []
    return list(
        get_user_model()
        .objects.annotate(crm_display_name=Trim(Concat("first_name", Value(" "), "last_name")))
        .filter(crm_display_name__iexact=wanted)
    )


def account_for_display_name(name):
    """The account a display name refers to, or None.

    A real account always beats a placeholder, an active one beats a deactivated one,
    and the oldest wins a tie.
    """
    matches = users_with_display_name(name)
    matches.sort(key=lambda user: (is_placeholder_user(user), not user.is_active, user.id))
    return matches[0] if matches else None


def placeholder_for_display_name(name):
    placeholders = [user for user in users_with_display_name(name) if is_placeholder_user(user)]
    return min(placeholders, key=lambda user: user.id) if placeholders else None


def user_for_name(name):
    if not name:
        return None
    # Forms send responsibles/managers as display names. Look for the person's own
    # account first: accounts created in Settings get a username derived from their
    # email, so the name-derived username below misses them and would silently create a
    # login-less duplicate that owns the case instead of the actual employee.
    existing = account_for_display_name(name)
    if existing:
        return existing
    User = get_user_model()
    user, _created = User.objects.get_or_create(username=username_from_name(name), defaults={"first_name": name})
    if not user.first_name:
        user.first_name = name
        user.save(update_fields=["first_name"])
    return user


ROLE_ACCESS = {
    "Адміністратор": ("admin", "Повний доступ"),
    "Адвокат": ("lawyer", "Справи, клієнти, календар"),
    "Помічник": ("assistant", "Задачі та документи"),
    "Бухгалтер": ("accountant", "Фінанси та звіти"),
}

ROLE_PERMISSIONS = {
    "admin": {
        "manage_users",
        "view_all_cases",
        "manage_clients",
        "manage_cases",
        "manage_tasks",
        "manage_documents",
        "manage_calendar",
        "manage_mailings",
        "manage_ai",
        "view_planner",
        "view_analytics",
        "view_finance",
        "manage_finance",
        "view_osint",
    },
    "lawyer": {
        "manage_clients",
        "manage_cases",
        "manage_calendar",
    },
    "assistant": {
        "manage_tasks",
        "manage_documents",
        "manage_calendar",
        "view_planner",
        "manage_ai",
    },
    "accountant": {
        "view_finance",
        "manage_finance",
        "view_analytics",
    },
}


PERMISSION_KEYS = (
    "manage_users",
    "manage_clients",
    "manage_cases",
    # Scope, not a module: see every client and case of the bureau, not only one's own.
    "view_all_cases",
    "manage_tasks",
    "manage_documents",
    "manage_calendar",
    "manage_mailings",
    "manage_ai",
    "view_planner",
    "view_analytics",
    "view_finance",
    "manage_finance",
    "view_osint",
)
ROLE_LABELS = {value: label for label, (value, _access) in ROLE_ACCESS.items()}
CASE_MEMBER_ROLES = {
    "lawyer": CaseMember.Role.LAWYER,
    "assistant": CaseMember.Role.ASSISTANT,
    "accountant": CaseMember.Role.ACCOUNTANT,
    "admin": CaseMember.Role.OBSERVER,
}


def initials_from_name(name):
    parts = [part for part in str(name or "").split() if part]
    return "".join(part[0].upper() for part in parts[:2]) or "К"


def profile_for_user(user):
    profile, _created = UserProfile.objects.get_or_create(
        user=user,
        defaults={
            "role": "assistant",
            "access_scope": ROLE_ACCESS["Помічник"][1],
            "photo_label": initials_from_name(user_name(user)),
        },
    )
    return profile


def iso_datetime(value):
    return value.isoformat() if value else None


def access_status_for_profile(profile):
    if profile.password_temporary:
        return "Пароль тимчасовий"
    if profile.last_login_at:
        return "Активний"
    return "Запрошено"


def serialize_system_user(user):
    profile = profile_for_user(user)
    name = user_name(user)
    role_label = profile.get_role_display()
    permission_keys = sorted(permissions_for_user(user), key=lambda item: PERMISSION_KEYS.index(item) if item in PERMISSION_KEYS else 999)
    assigned_cases = assigned_cases_for_user(user)
    return {
        "id": user.id,
        "name": name,
        "email": user.email,
        "role": role_label,
        "roleKey": profile.role,
        "access": profile.access_scope or ROLE_ACCESS.get(role_label, ("", ""))[1],
        "permissionKeys": permission_keys,
        "permissions": permission_flags(permission_keys),
        "photo": profile.photo_label or initials_from_name(name),
        "phone": profile.phone,
        "active": user.is_active and profile.is_active_member,
        "accessStatus": access_status_for_profile(profile),
        "passwordTemporary": profile.password_temporary,
        "mustChangePassword": profile.password_temporary,
        "passwordUpdatedAt": iso_datetime(profile.password_updated_at),
        "lastLoginAt": iso_datetime(profile.last_login_at),
        "caseScope": "all" if "view_all_cases" in permission_keys else "assigned",
        "assignedCaseIds": [case.number for case in assigned_cases],
        "assignedCases": [
            {
                "id": case.number,
                "title": case.title,
                "client": case.client.full_name if case.client else "",
            }
            for case in assigned_cases[:8]
        ],
        "assignedCasesCount": assigned_cases.count(),
    }


def upsert_system_user(data, user=None):
    name = data.get("name") or user_name(user) or ""
    email = str(data.get("email") or (user.email if user else "")).strip().lower()
    role_label = data.get("role") or "Помічник"
    role, default_access = ROLE_ACCESS.get(role_label, ROLE_ACCESS["Помічник"])
    access = data.get("access") or default_access
    if not user:
        User = get_user_model()
        username = username_from_name(email or name)
        # If this person was picked by name before they had an account, reuse that
        # stand-in so the cases and tasks already assigned to them stay with them.
        user = User.objects.filter(username=username).first() or placeholder_for_display_name(name)
        if not user:
            user = User.objects.create(username=username, first_name=name, email=email)
    user.first_name = name
    user.email = email
    user.is_staff = role == "admin"
    user.is_superuser = role == "admin"
    user.is_active = True
    password_changed = bool(data.get("password"))
    if data.get("password"):
        user.set_password(data["password"])
    user.save()
    profile = profile_for_user(user)
    profile.role = role
    profile.access_scope = access
    profile.photo_label = data.get("photo") or initials_from_name(name)
    if "permissionKeys" in data:
        profile.module_permissions = sanitize_permission_keys(data.get("permissionKeys"))
    elif "permissions" in data:
        profile.module_permissions = sanitize_permission_keys([
            key for key, enabled in (data.get("permissions") or {}).items() if enabled
        ])
    elif "role" in data:
        profile.module_permissions = []
    if password_changed:
        profile.password_temporary = bool(data.get("passwordTemporary", data.get("mustChangePassword", True)))
        profile.password_updated_at = timezone.now()
    elif "passwordTemporary" in data or "mustChangePassword" in data:
        profile.password_temporary = bool(data.get("passwordTemporary", data.get("mustChangePassword")))
    profile.is_active_member = True
    profile.save()
    update_user_case_members(user, data)
    return user


def upsert_client(data, client=None):
    client = client or Client()
    client.full_name = data.get("name", client.full_name or "")
    client.client_type = data.get("clientType", client.client_type or "Фізична особа")
    client.phone = data.get("phone", client.phone or "")
    client.email = data.get("email", client.email or "")
    client.address = data.get("address", client.address or "")
    client.telegram_username = data.get("telegramUsername", client.telegram_username or "")
    client.telegram_connected = bool(data.get("telegram", client.telegram_connected))
    client.photo_url = data.get("photoUrl", client.photo_url or "")
    client.show_photo = bool(data.get("showPhoto", client.show_photo))
    client.request_summary = data.get("request", client.request_summary or "")
    client.source = data.get("source", client.source or "")
    client.status = data.get("status", client.status or "Новий")
    client.responsible = user_for_name(data.get("manager")) or client.responsible
    client.consent_to_marketing = bool(data.get("consent", client.status != "Не турбувати"))
    client.risk_level = data.get("risk", client.risk_level or "Середній")
    client.next_action = data.get("nextAction", client.next_action or "")
    client.notes = data.get("notes", client.notes or "")
    client.added_at = parse_date(data.get("added")) or client.added_at or timezone.localdate()
    client.last_contact_at = parse_date(data.get("lastContact")) or timezone.localdate()
    client.save()

    if "communications" in data:
        client.communications.all().delete()
        for row in data.get("communications") or []:
            ClientCommunication.objects.create(
                client=client,
                date=parse_date(row.get("date")),
                channel=row.get("channel", ""),
                title=row.get("title", ""),
                status=row.get("status", ""),
                author=user_for_name(row.get("author") or data.get("manager")),
                case=Case.objects.filter(number=row.get("caseId")).first() if row.get("caseId") else None,
            )
    return client


def upsert_client_communication(data, communication=None, client=None):
    communication = communication or ClientCommunication()
    client = client or Client.objects.filter(pk=data.get("clientId") or communication.client_id).first()
    if not client:
        raise Http404("Client not found")
    communication.client = client
    communication.date = parse_date(data.get("date")) or communication.date or timezone.localdate()
    communication.channel = data.get("channel", communication.channel or "CRM")
    communication.title = data.get("title", communication.title or "")
    communication.status = data.get("status", communication.status or "")
    communication.author = user_for_name(data.get("author") or data.get("manager")) or communication.author
    communication.case = Case.objects.filter(number=data.get("caseId")).first() if data.get("caseId") else communication.case
    communication.save()
    client.last_contact_at = communication.date or timezone.localdate()
    client.save(update_fields=["last_contact_at", "updated_at"])
    return communication


def next_case_number():
    year = timezone.localdate().year
    prefix = f"{year}/"
    values = Case.objects.filter(number__startswith=prefix).values_list("number", flat=True)
    suffixes = []
    for value in values:
        try:
            suffixes.append(int(str(value).split("/", 1)[1]))
        except (IndexError, ValueError):
            continue
    return f"{year}/{max(suffixes, default=1111) + 1}"


class CaseNumberInUse(Exception):
    """Raised when the requested case number already belongs to another case.

    The case number is a free-form string (the customer types anything), but the
    column is unique — so both creating and renaming must reject duplicates with a
    clean 400 instead of letting the DB raise an IntegrityError (500).
    """

    def __init__(self, number):
        self.number = number
        super().__init__(number)


def upsert_case(data, case=None):
    case = case or Case()
    if not case.pk:
        number = str(data.get("id") or data.get("number") or "").strip() or next_case_number()
        if Case.objects.filter(number=number).exists():
            raise CaseNumberInUse(number)
        case.number = number
    else:
        # Renaming an existing case: the customer wants editable, free-form numbers.
        # The URL already identifies the case, so only the explicit `number` field
        # triggers a rename (never the redundant `id` echoed back in the body).
        new_number = str(data.get("number") or "").strip()
        if new_number and new_number != case.number:
            if Case.objects.filter(number=new_number).exclude(pk=case.pk).exists():
                raise CaseNumberInUse(new_number)
            case.number = new_number

    client = Client.objects.filter(pk=data.get("clientId") or case.client_id).first()
    if not client:
        raise Http404("Client not found")

    case.client = client
    case.title = data.get("title", case.title or "")
    case.practice_area = data.get("type", case.practice_area or "")
    case.stage = data.get("stage", case.stage or "")
    case.status = data.get("status", case.status or "В роботі")
    case.priority = data.get("priority", case.priority or "Середній")
    case.responsible = user_for_name(data.get("responsible")) or case.responsible
    case.court_or_authority = data.get("court", case.court_or_authority or "")
    case.authority_type = data.get("authorityType", case.authority_type or "")
    case.authority_address = data.get("authorityAddress", case.authority_address or "")
    case.authority_contact = data.get("authorityContact", case.authority_contact or "")
    case.authority_email = data.get("authorityEmail", case.authority_email or "")
    parties = data.get("parties")
    if isinstance(parties, list):
        case.parties = [
            {
                "name": str(row.get("name") or "").strip()[:255],
                "status": str(row.get("status") or "").strip()[:128],
                "address": str(row.get("address") or "").strip()[:255],
                "contact": str(row.get("contact") or "").strip()[:128],
                "email": str(row.get("email") or "").strip()[:255],
            }
            for row in parties
            if isinstance(row, dict) and any(str(row.get(key) or "").strip() for key in ("name", "status", "address", "contact", "email"))
        ]
    case.description = data.get("description", case.description or "")
    case.opened_at = parse_date(data.get("opened")) or case.opened_at or timezone.localdate()
    case.deadline_at = parse_date(data.get("deadline")) or case.deadline_at
    case.income_amount = data.get("income", case.income_amount or 0)
    case.paid_amount = data.get("paid", case.paid_amount or 0)
    case.debt_amount = data.get("debt", case.debt_amount or 0)
    if "firstPaymentDate" in data:
        case.first_payment_at = parse_date(data.get("firstPaymentDate"))
    if "nextPaymentDue" in data:
        case.next_payment_due_at = parse_date(data.get("nextPaymentDue"))
    case.finance_comment = data.get("financeComment", case.finance_comment or "")
    case.history = data.get("history", case.history or [])
    case.procedural_actions = data.get("proceduralActions", case.procedural_actions or [])
    case.document_folders = data.get("folders", case.document_folders or [])
    case.save()
    sync_case_members_from_payload(case, data)
    return case


def upsert_task(data, task=None):
    task = task or Task()
    case = Case.objects.filter(number=data.get("caseId") or (task.case.number if task.case else "")).first()
    if not case:
        raise Http404("Case not found")

    client = Client.objects.filter(pk=data.get("clientId") or case.client_id or task.client_id).first()
    planner_at = parse_datetime(data.get("plannerAt"))
    if not planner_at and data.get("plannerDate"):
        planner_at = parse_datetime(f"{data.get('plannerDate')} {data.get('plannerTime') or '09:00'}")

    task.case = case
    task.client = client or case.client
    task.title = data.get("title", task.title or "")
    task.responsible = user_for_name(data.get("responsible")) or task.responsible
    task.due_at = parse_datetime(data.get("due") or data.get("dueText")) or task.due_at
    task.priority = data.get("priority", task.priority or "Середній")
    task.status = data.get("status", task.status or "Нова")
    task.source = data.get("source", task.source or "manual")
    task.description = data.get("description", task.description or "")
    task.comment = data.get("comment", task.comment or "")
    task.coexecutors = data.get("coexecutors", task.coexecutors or [])
    task.show_in_calendar = bool(data.get("showInCalendar", task.show_in_calendar))
    task.planner_manual = bool(data.get("plannerManual", task.planner_manual))
    task.planner_important = bool(data.get("plannerImportant", task.planner_important))
    task.planner_at = planner_at or task.planner_at
    task.reminder_enabled = bool(data.get("reminderEnabled", task.reminder_enabled))
    task.reminder_before = data.get("reminderBefore", task.reminder_before or "")
    task.reminder_channel = data.get("reminderChannel", task.reminder_channel or "")
    task.subtasks = data.get("subtasks", task.subtasks or [])
    task.comments = data.get("comments", task.comments or [])
    task.history = data.get("history", task.history or [])
    task.save()
    assign_task_case_members(task)
    return task


def upsert_document(data, document=None):
    document = document or CaseDocument()
    case = Case.objects.filter(number=data.get("caseId") or (document.case.number if document.case_id else "")).first()
    # case may be None — a standalone Документообіг document that can be linked to a case later.
    document.case = case
    document.title = data.get("name", document.title or "")
    document.document_type = data.get("type", document.document_type or "Інше")
    document.status = data.get("status", document.status or "Чернетка")
    document.folder = data.get("folder") or document.folder or "Процесуальні документи"
    document.external_url = data.get("url", document.external_url or "")
    document.submitted_at = parse_date(data.get("submitted")) or document.submitted_at
    document.response_due_at = parse_date(data.get("responseDue")) or document.response_due_at
    document.responsible_name = data.get("responsible", document.responsible_name or (user_name(case.responsible) if case else ""))
    document.comment = data.get("comment", document.comment or "")
    document.content = data.get("content", document.content or "")
    document.history = data.get("history", document.history or [])
    document.save()
    if case:
        ensure_case_member(case, user_for_name(document.responsible_name))
    return document


DOCUMENT_FILE_TOKEN_SALT = "crm.document-file-access"
# Long enough for ONLYOFFICE to fetch when opening a doc, short enough that a leaked
# file URL stops working quickly. Browser downloads fall back to session case-access.
DOCUMENT_FILE_TOKEN_MAX_AGE = 60 * 60  # seconds


def document_file_token(document):
    # Signed, expiring, scoped capability token (replaces the old eternal sha1 digest
    # that bypassed case access forever once a URL leaked).
    return signing.dumps({"id": document.id, "name": document.file.name}, salt=DOCUMENT_FILE_TOKEN_SALT)


def document_file_url(request, document):
    if not document.file:
        return ""
    path = reverse("document_file", kwargs={"document_id": document.id})
    signed_path = f"{path}?token={document_file_token(document)}"
    return request.build_absolute_uri(signed_path) if request else signed_path


def document_callback_url(request, document):
    path = reverse("document_onlyoffice_callback", kwargs={"document_id": document.id})
    return request.build_absolute_uri(path) if request else path


def onlyoffice_server_resource_url(request, url):
    server_access_url = normalized_onlyoffice_url(onlyoffice_settings().get("serverAccessUrl"))
    if not server_access_url or not request or not url:
        return url
    current_origin = request.build_absolute_uri("/").rstrip("/")
    if url.startswith(current_origin):
        return f"{server_access_url}{url[len(current_origin):]}"
    return url


def has_valid_document_file_token(request, document):
    token = request.GET.get("token") or ""
    if not token:
        return False
    try:
        data = signing.loads(token, salt=DOCUMENT_FILE_TOKEN_SALT, max_age=DOCUMENT_FILE_TOKEN_MAX_AGE)
    except signing.BadSignature:
        return False
    return isinstance(data, dict) and data.get("id") == document.id and data.get("name") == document.file.name


def safe_document_upload_name(document, uploaded_name="document.docx"):
    _, ext = os.path.splitext(uploaded_name or "")
    ext = ext.lower() if ext else ".docx"
    if ext not in {".doc", ".docx", ".odt", ".rtf", ".txt", ".pdf", ".xls", ".xlsx", ".png", ".jpg", ".jpeg"}:
        ext = ".docx"
    slug = re.sub(r"[^0-9A-Za-zА-Яа-яІіЇїЄєҐґ_-]+", "-", document.title or "document").strip("-")[:80] or "document"
    return f"{document.id}-{slug}{ext}"


def datetime_from_parts(date_value, time_value, fallback=None):
    if not date_value:
        return fallback
    return parse_datetime(f"{date_value} {time_value or '09:00'}")


def upsert_event(data, event=None):
    event = event or CalendarEvent()
    case = Case.objects.filter(number=data.get("caseId") or (event.case.number if event.case_id else "")).first()
    client = Client.objects.filter(pk=data.get("clientId") or (case.client_id if case else event.client_id)).first()
    if data.get("caseId") and not case:
        raise Http404("Case not found")
    if data.get("clientId") and not client:
        raise Http404("Client not found")

    starts_at = datetime_from_parts(data.get("date"), data.get("time")) or parse_datetime(data.get("startsAt")) or event.starts_at
    ends_at = datetime_from_parts(data.get("date"), data.get("endTime")) or parse_datetime(data.get("endsAt")) or event.ends_at

    event.title = data.get("title", event.title or "")
    event.event_type = data.get("type", event.event_type or "Інше")
    event.starts_at = starts_at or event.starts_at or timezone.now()
    if ends_at and ends_at <= event.starts_at:
        ends_at = event.starts_at + timedelta(hours=1)
    event.ends_at = ends_at
    event.client = client or event.client or (case.client if case else None)
    event.case = case or event.case
    event.authority = data.get("authority", event.authority or "")
    event.location = data.get("location", event.location or "")
    event.responsible = user_for_name(data.get("responsible")) or event.responsible
    event.description = data.get("description", event.description or "")
    event.recurrence = data.get("recurrence", event.recurrence or "")
    reminder_enabled = bool(data.get("reminderEnabled")) if "reminderEnabled" in data else bool(event.reminder_channels)
    if reminder_enabled:
        event.reminder_before = data.get("reminderBefore", event.reminder_before or "За 1 день")
        event.reminder_channels = data.get("reminderChannels", event.reminder_channels or "CRM")
        event.reminder_recipients = data.get("reminderRecipients", event.reminder_recipients or "Відповідальний юрист + клієнт")
    else:
        event.reminder_before = ""
        event.reminder_channels = ""
        event.reminder_recipients = ""
    event.reminder_log = data.get("reminderLog", event.reminder_log or [])
    event.status = data.get("status", event.status or "Заплановано")
    event.procedural_action = bool(data.get("proceduralAction", event.procedural_action))
    event.save()
    ensure_case_member(case, event.responsible)
    return event


def next_invoice_number():
    year = timezone.localdate().year
    prefix = f"INV-{year}-"
    values = Invoice.objects.filter(number__startswith=prefix).values_list("number", flat=True)
    suffixes = []
    for value in values:
        try:
            suffixes.append(int(str(value).rsplit("-", 1)[1]))
        except (IndexError, ValueError):
            continue
    return f"{prefix}{max(suffixes, default=0) + 1:04d}"


def finance_note(title, comment=""):
    return json.dumps({"title": title or "", "comment": comment or ""}, ensure_ascii=False)


def parse_finance_note(value, fallback_title=""):
    try:
        payload = json.loads(value or "{}")
    except json.JSONDecodeError:
        return {"title": value or fallback_title, "comment": value or ""}
    return {
        "title": payload.get("title") or fallback_title,
        "comment": payload.get("comment") or "",
    }


def finance_date_value(value):
    return date_value(value) if value else ""


def serialize_finance_payment(item):
    note = parse_finance_note(item.comment, "Оплата за правову допомогу")
    return {
        "id": f"payment-{item.id}",
        "date": finance_date_value(item.paid_at),
        "type": "Надходження",
        "title": note["title"],
        "caseId": item.case.number if item.case else "",
        "client": item.client.full_name if item.client else "",
        "amount": money(item.amount),
        "status": "Оплачено",
        "method": item.method or "Банківський переказ",
        "comment": note["comment"],
        "custom": True,
    }


def serialize_finance_expense(item):
    return {
        "id": f"expense-{item.id}",
        "date": finance_date_value(item.spent_at),
        "type": "Витрата",
        "title": item.category,
        "caseId": item.case.number if item.case else "",
        "client": item.client.full_name if item.client else "",
        "amount": -money(item.amount),
        "status": "Оплачено",
        "method": "Картка",
        "comment": item.comment,
        "custom": True,
    }


def serialize_salary(item):
    base = money(item.base)
    bonus = money(item.bonus)
    return {
        "id": f"salary-{item.id}",
        "name": item.employee_name,
        "role": item.role or "Співробітник",
        "base": base,
        "bonus": bonus,
        "total": base + bonus,
        "status": item.status or "Готово",
        "date": item.accrued_on.strftime("%d.%m.%Y") if item.accrued_on else "",
        "comment": item.comment or "",
        "custom": True,
    }


def upsert_salary(data, item=None):
    item = item or Salary()
    item.employee_name = data.get("name") or item.employee_name or ""
    item.role = data.get("role") or item.role or ""
    item.base = decimal_value(data.get("base"))
    item.bonus = decimal_value(data.get("bonus"))
    item.status = data.get("status") or "Готово"
    item.accrued_on = parse_date(data.get("date")) or item.accrued_on or timezone.localdate()
    item.comment = data.get("comment") or ""
    item.save()
    return item


def salary_pk_from_id(salary_id):
    return str(salary_id).split("salary-", 1)[-1]


def finance_document_links_invoice(document, invoice_number):
    needle = str(invoice_number or "").strip()
    if not needle:
        return False
    haystack = " ".join([
        document.title or "",
        document.comment or "",
        " ".join(str(row.get("text", "")) for row in (document.history or []) if isinstance(row, dict)),
    ])
    if needle in haystack:
        return True
    return any(
        isinstance(row, dict) and str(row.get("invoiceNumber") or row.get("financeLinkNumber") or "").strip() == needle
        for row in (document.history or [])
    )


def finance_invoice_documents(invoice):
    documents = CaseDocument.objects.filter(
        case=invoice.case,
        document_type="Рахунок",
        folder="Фінансові документи",
    ).order_by("-id")
    return [document for document in documents if finance_document_links_invoice(document, invoice.number)]


def invoice_number_from_finance_document(document):
    for row in document.history or []:
        if isinstance(row, dict):
            marker = str(row.get("invoiceNumber") or row.get("financeLinkNumber") or "").strip()
            if marker:
                return marker
    for source in (document.comment or "", document.title or ""):
        match = re.search(r"Номер рахунку:\s*([^\n]+)", source)
        if match:
            return match.group(1).strip()
    return ""


def serialize_finance_invoice(item):
    documents = finance_invoice_documents(item)
    document = documents[0] if documents else None
    return {
        "id": f"invoice-{item.id}",
        "date": finance_date_value(item.issued_at),
        "type": "Рахунок",
        "title": item.number,
        "caseId": item.case.number if item.case else "",
        "client": item.client.full_name if item.client else "",
        "amount": money(item.amount),
        "status": item.status or "Очікується",
        "method": "Документ",
        "custom": True,
        "documentId": document.id if document else "",
    }


def serialize_finance_act(document):
    return {
        "id": f"document-{document.id}",
        "documentId": document.id,
        "date": finance_date_value(document.submitted_at),
        "type": "Акт",
        "title": document.title,
        "caseId": document.case.number if document.case else "",
        "client": document.case.client.full_name if document.case and document.case.client else "",
        "amount": 0,
        "status": document.status or "Чернетка",
        "method": "Документ",
        "comment": document.comment,
        "custom": True,
    }


def finance_cases_scope(request):
    user = current_demo_user(request)
    return None if user_can_see_all_cases(user) else accessible_case_queryset(request)


def scoped_case_queryset(queryset, cases_queryset):
    return queryset if cases_queryset is None else queryset.filter(case__in=cases_queryset)


def finance_operations_payload(cases_queryset=None):
    payments = [
        serialize_finance_payment(item)
        for item in scoped_case_queryset(Payment.objects.select_related("case", "client"), cases_queryset)
    ]
    expenses = [
        serialize_finance_expense(item)
        for item in scoped_case_queryset(Expense.objects.select_related("case", "client"), cases_queryset)
    ]
    invoices = [
        serialize_finance_invoice(item)
        for item in scoped_case_queryset(Invoice.objects.select_related("case", "client"), cases_queryset)
    ]
    acts = [
        serialize_finance_act(item)
        for item in scoped_case_queryset(
            CaseDocument.objects.select_related("case", "case__client").filter(document_type="Акт", folder="Фінансові документи"),
            cases_queryset,
        )
    ]
    return sorted(
        [*payments, *expenses, *invoices, *acts],
        key=lambda item: parse_date(item.get("date")) or timezone.localdate(),
        reverse=True,
    )


def recalculate_case_debt(case):
    case.debt_amount = max(case.income_amount - case.paid_amount, 0)
    case.save(update_fields=["income_amount", "paid_amount", "debt_amount", "finance_comment", "history"])


def docx_text(value):
    return escape(str(value or ""))


def money_label(value):
    return f"{money(value):,.0f}".replace(",", " ")


def docx_run(text, bold=False, size=22):
    props = f"<w:rPr>{'<w:b/>' if bold else ''}<w:sz w:val=\"{size}\"/></w:rPr>"
    return f"<w:r>{props}<w:t>{docx_text(text)}</w:t></w:r>"


def docx_paragraph(text="", bold=False, size=22, align="left", spacing_after=120):
    return (
        "<w:p>"
        f"<w:pPr><w:jc w:val=\"{align}\"/><w:spacing w:after=\"{spacing_after}\"/></w:pPr>"
        f"{docx_run(text, bold=bold, size=size)}"
        "</w:p>"
    )


def docx_paragraphs(text="", bold=False, size=22, align="left", spacing_after=120):
    lines = str(text or "").splitlines() or [""]
    return "".join(docx_paragraph(line, bold=bold, size=size, align=align, spacing_after=spacing_after) for line in lines)


def docx_cell(text="", bold=False, width=2400, shading="", align="left"):
    shade = f'<w:shd w:fill="{shading}"/>' if shading else ""
    return (
        "<w:tc>"
        f"<w:tcPr><w:tcW w:w=\"{width}\" w:type=\"dxa\"/>{shade}</w:tcPr>"
        f"{docx_paragraph(text, bold=bold, align=align, spacing_after=0)}"
        "</w:tc>"
    )


def docx_table(rows, header=True, widths=None, aligns=None):
    body = []
    for index, row in enumerate(rows):
        shading = "EAF4FF" if header and index == 0 else ""
        cells = []
        for cell_index, cell in enumerate(row):
            width = widths[cell_index] if widths and cell_index < len(widths) else 2400
            align = aligns[cell_index] if aligns and cell_index < len(aligns) else "left"
            cells.append(docx_cell(cell, bold=header and index == 0, width=width, shading=shading, align=align))
        body.append("<w:tr>" + "".join(cells) + "</w:tr>")
    return (
        "<w:tbl>"
        '<w:tblPr><w:tblW w:w="0" w:type="auto"/>'
        '<w:tblBorders><w:top w:val="single" w:sz="6" w:color="CBD8E6"/>'
        '<w:left w:val="single" w:sz="6" w:color="CBD8E6"/>'
        '<w:bottom w:val="single" w:sz="6" w:color="CBD8E6"/>'
        '<w:right w:val="single" w:sz="6" w:color="CBD8E6"/>'
        '<w:insideH w:val="single" w:sz="6" w:color="CBD8E6"/>'
        '<w:insideV w:val="single" w:sz="6" w:color="CBD8E6"/></w:tblBorders></w:tblPr>'
        + "".join(body)
        + "</w:tbl>"
    )


def finance_bureau_details():
    try:
        bureau = serialize_crm_settings()["bureau"]
    except Exception:
        bureau = CRMSettings.DEFAULT_BUREAU
    name = bureau.get("name") or CRMSettings.DEFAULT_BUREAU["name"]
    return {
        "name": name,
        "email": bureau.get("email") or CRMSettings.DEFAULT_BUREAU["email"],
        "phone": bureau.get("phone") or CRMSettings.DEFAULT_BUREAU["phone"],
        "address": bureau.get("address") or CRMSettings.DEFAULT_BUREAU["address"],
        "website": bureau.get("website") or CRMSettings.DEFAULT_BUREAU["website"],
        "signature": f"{name}\n{bureau.get('phone') or CRMSettings.DEFAULT_BUREAU['phone']}\n{bureau.get('email') or CRMSettings.DEFAULT_BUREAU['email']}",
    }


def docx_bytes(elements):
    body = "".join(elements)
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}<w:sectPr><w:pgSz w:w=\"11906\" w:h=\"16838\"/>"
        '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"/></w:sectPr></w:body>'
        "</w:document>"
    )
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>",
        )
        archive.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>",
        )
        archive.writestr("word/document.xml", document_xml)
    return buffer.getvalue()


# ── Складання документів з .docx-шаблону (плейсхолдери {{назва}}) ──────────────
# Дозволяє AI-помічнику зібрати готовий документ на основі зразка, зберігаючи
# оформлення зразка (шапка, стилі, таблиці) — на відміну від docx_bytes(), що
# збирає документ «з нуля». Працює на рівні абзаців без зовнішніх бібліотек.
TEMPLATE_FOLDER = "Шаблони документів"
_DOCX_PART_RE = re.compile(r"^word/(?:document|header\d*|footer\d*)\.xml$")
_DOCX_TEXT_RE = re.compile(r"<w:t\b[^>]*>(.*?)</w:t>", re.S)
_DOCX_PARAGRAPH_RE = re.compile(r"<w:p\b.*?</w:p>", re.S)
# Назви полів: літери/цифри/пробіл і кілька службових символів, напр. {{ Сума, грн }}.
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([^\{\}]+?)\s*\}\}")


def _docx_unescape(text):
    return (
        text.replace("&lt;", "<").replace("&gt;", ">")
        .replace("&quot;", '"').replace("&apos;", "'").replace("&amp;", "&")
    )


def docx_placeholder_names(raw):
    """Повертає впорядкований унікальний перелік назв {{плейсхолдерів}} у .docx.

    Читає тіло, колонтитули; склеює текст усіх w:t в межах абзацу, тому знаходить
    плейсхолдери, навіть коли Word розбив «{{...}}» на кілька run-ів.
    """
    names, seen = [], set()
    try:
        with ZipFile(BytesIO(raw)) as archive:
            parts = [name for name in archive.namelist() if _DOCX_PART_RE.match(name)]
            for part in parts:
                xml = archive.read(part).decode("utf-8", errors="ignore")
                for para in _DOCX_PARAGRAPH_RE.findall(xml):
                    text = _docx_unescape("".join(_DOCX_TEXT_RE.findall(para)))
                    if "{{" not in text:
                        continue
                    for match in _PLACEHOLDER_RE.finditer(text):
                        key = match.group(1).strip()
                        if key and key not in seen:
                            seen.add(key)
                            names.append(key)
    except Exception:
        return []
    return names


def render_docx_template(raw, values):
    """Підставляє значення у {{плейсхолдери}} .docx, зберігаючи оформлення зразка.

    Абзац із плейсхолдером збирається в один run (успадковує властивості першого
    run-а), тому працює навіть із плейсхолдерами, розбитими Word-ом на кілька run-ів;
    абзаци без плейсхолдерів залишаються незмінними байт-у-байт (шапка, стилі, таблиці).
    Невідомий ключ лишається як «{{назва}}», щоб його було видно й легко дозаповнити.
    """
    def fill_part(xml):
        def repl_para(match):
            para = match.group(0)
            texts = _DOCX_TEXT_RE.findall(para)
            if not texts:
                return para
            joined = _docx_unescape("".join(texts))
            if "{{" not in joined:
                return para
            filled = _PLACEHOLDER_RE.sub(
                lambda ph: str(values.get(ph.group(1).strip(), ph.group(0))), joined
            )
            ppr = re.search(r"<w:pPr>.*?</w:pPr>", para, re.S)
            ppr_xml = ppr.group(0) if ppr else ""
            rpr = re.search(r"<w:rPr>.*?</w:rPr>", para, re.S)
            rpr_xml = rpr.group(0) if rpr else ""
            safe = escape(filled).replace("\n", '</w:t><w:br/><w:t xml:space="preserve">')
            run = f'<w:r>{rpr_xml}<w:t xml:space="preserve">{safe}</w:t></w:r>'
            return f"<w:p>{ppr_xml}{run}</w:p>"

        return _DOCX_PARAGRAPH_RE.sub(repl_para, xml)

    with ZipFile(BytesIO(raw)) as src:
        names = src.namelist()
        parts = {name: src.read(name) for name in names}
    out = BytesIO()
    with ZipFile(out, "w", ZIP_DEFLATED) as dst:
        for name in names:
            data = parts[name]
            if _DOCX_PART_RE.match(name):
                data = fill_part(data.decode("utf-8", errors="ignore")).encode("utf-8")
            dst.writestr(name, data)
    return out.getvalue()


def finance_document_elements(case, document_type, title, amount, date, comment, document_number="", document_due=None, work_period="", template="Основний шаблон"):
    client_name = case.client.full_name if case.client else "Клієнт не вказаний"
    client_phone = case.client.phone if case.client else ""
    client_email = case.client.email if case.client else ""
    bureau = finance_bureau_details()
    template = template or "Основний шаблон"
    amount_text = f"{money_label(amount)} грн"
    doc_number = document_number or f"{document_type.upper()}-{case.number.replace('/', '-')}"
    short = template == "Короткий шаблон"
    detailed = template == "Детальний шаблон"
    service_name = title or ("Правова допомога" if document_type == "Рахунок" else "Юридичні послуги")
    service_rows = [
        ["№", "Послуга", "К-сть", "Ціна", "Сума"],
        ["1", service_name, "1", amount_text, amount_text],
    ]
    party_rows = [
        ["Виконавець", bureau["name"]],
        ["Адреса виконавця", bureau["address"]],
        ["Контакти виконавця", f"{bureau['phone']} · {bureau['email']}"],
        ["Замовник", client_name],
        ["Контакти замовника", " · ".join(part for part in [client_phone, client_email] if part) or "не вказано"],
        ["Справа", f"№{case.number} · {case.title}"],
    ]
    if document_type == "Рахунок":
        title_text = "РАХУНОК НА ОПЛАТУ"
        elements = [
            docx_paragraph(bureau["name"], bold=True, size=24, align="center", spacing_after=40),
            docx_paragraph(f"{bureau['address']} · {bureau['phone']} · {bureau['email']}", size=18, align="center", spacing_after=220),
            docx_paragraph(f"{title_text} № {doc_number}", bold=True, size=32, align="center", spacing_after=60),
            docx_paragraph(f"від {date_value(date)}", size=22, align="center", spacing_after=220),
        ]
        if short:
            elements.extend([
                docx_table([
                    ["Клієнт", client_name],
                    ["Справа", f"№{case.number}"],
                    ["Строк оплати", date_value(document_due) if document_due else date_value(date)],
                ], header=False, widths=[2200, 6800]),
                docx_paragraph("", spacing_after=80),
            ])
        else:
            elements.extend([
                docx_table(party_rows, header=False, widths=[2400, 6600]),
                docx_paragraph("", spacing_after=120),
            ])
        elements.extend([
            docx_paragraph(f"Строк оплати: {date_value(document_due) if document_due else date_value(date)}", bold=True),
            docx_table(service_rows, widths=[700, 5000, 900, 1500, 1500], aligns=["center", "left", "center", "right", "right"]),
            docx_paragraph(f"Разом до сплати: {amount_text}", bold=True, size=24, align="right", spacing_after=220),
        ])
        if not short:
            elements.extend([
                docx_paragraph("Призначення платежу", bold=True, size=24),
                docx_paragraph(f"Оплата правової допомоги за справою №{case.number}. Рахунок сформовано CRM та прикріплено до папки «Фінансові документи».", spacing_after=160),
            ])
        if detailed:
            elements.extend([
                docx_paragraph("Умови оплати", bold=True, size=24),
                docx_paragraph("Оплата здійснюється на підставі цього рахунку. Після надходження коштів CRM зменшує поточну заборгованість у фінансах справи."),
                docx_paragraph("Документ можна відкрити та відредагувати в ONLYOFFICE перед надсиланням клієнту.", spacing_after=160),
            ])
        if comment and not short:
            elements.extend([docx_paragraph("Коментар", bold=True, size=24), docx_paragraphs(comment, spacing_after=80)])
    else:
        period = work_period or "період не вказано"
        elements = [
            docx_paragraph(f"АКТ ВИКОНАНИХ РОБІТ № {doc_number}", bold=True, size=32, align="center", spacing_after=60),
            docx_paragraph(f"від {date_value(date)}", size=22, align="center", spacing_after=220),
            docx_table(party_rows, header=False, widths=[2400, 6600]),
            docx_paragraph("", spacing_after=120),
            docx_paragraph(f"Період виконання робіт: {period}", bold=True),
            docx_table(service_rows, widths=[700, 5000, 900, 1500, 1500], aligns=["center", "left", "center", "right", "right"]),
            docx_paragraph(f"Загальна вартість послуг: {amount_text}", bold=True, size=24, align="right", spacing_after=160),
            docx_paragraph("Сторони підтверджують, що послуги надані належним чином, у погодженому обсязі та прийняті Замовником.", spacing_after=160),
        ]
        if detailed:
            elements.extend([
                docx_paragraph("Зміст виконаних робіт", bold=True, size=24),
                docx_paragraph(f"Юридичний супровід у справі №{case.number}: консультації, підготовка процесуальних матеріалів, аналіз документів та комунікація зі сторонами.", spacing_after=160),
                docx_paragraph("Зауваження сторін", bold=True, size=24),
                docx_paragraph("На момент підписання цього акта зауваження щодо строків, якості та обсягу наданих послуг відсутні."),
            ])
        if comment and not short:
            elements.extend([docx_paragraph("Коментар", bold=True, size=24), docx_paragraphs(comment, spacing_after=80)])
    elements.extend([
        docx_paragraph("", spacing_after=240),
        docx_table([
            ["Виконавець", "Замовник"],
            ["________________________", "________________________"],
            [bureau["signature"], client_name],
        ], header=False, widths=[4500, 4500]),
    ])
    return elements


def create_finance_document(case, title, document_type, status, amount, date, comment, document_number="", document_due=None, work_period="", template="Основний шаблон", finance_link_number=""):
    link_number = finance_link_number or document_number
    document_marker = f"Номер рахунку: {link_number}" if document_type == "Рахунок" and link_number else ""
    full_comment = "\n".join(part for part in [comment or "", document_marker] if part).strip()
    finance_history = [{
        "date": date_value(timezone.localdate()),
        "kind": "finance_document",
        "documentType": document_type,
        "invoiceNumber": link_number if document_type == "Рахунок" else "",
        "financeLinkNumber": link_number,
        "text": f"Фінансовий документ створено CRM: {document_type}.",
    }]
    document = CaseDocument.objects.create(
        case=case,
        title=f"{document_type}: {title} · №{case.number}.docx",
        document_type=document_type,
        status=status,
        folder="Фінансові документи",
        submitted_at=date,
        comment=f"{full_comment} Сума: {money(amount):,.0f} грн.".strip(),
        history=finance_history,
    )
    content = docx_bytes(
        finance_document_elements(
            case,
            document_type,
            title,
            amount,
            date,
            comment,
            document_number=document_number,
            document_due=document_due,
            work_period=work_period,
            template=template,
        ),
    )
    document.file.save(safe_document_upload_name(document, document.title), ContentFile(content), save=True)
    return document


def create_finance_operation(data):
    case = Case.objects.select_related("client").filter(number=data.get("caseId")).first()
    if not case:
        raise Http404("Case not found")
    action = data.get("action") or ""
    operation_type = data.get("type") or data.get("operationType") or ""
    amount = decimal_value(data.get("amount"))
    date = parse_date(data.get("date")) or timezone.localdate()
    title = data.get("title") or "Фінансова операція"
    status = data.get("status") or "Оплачено"
    method = data.get("method") or "Банківський переказ"
    comment = data.get("comment") or ""
    document_number = data.get("documentNumber") or ""
    document_due = parse_date(data.get("documentDue"))
    work_period = data.get("workPeriod") or ""
    document_template = data.get("documentTemplate") or "Основний шаблон"
    history = case.history or []

    if action == "income" or operation_type == "Надходження":
        payment = Payment.objects.create(
            case=case,
            client=case.client,
            amount=amount,
            paid_at=date,
            method=method,
            comment=finance_note(title, comment),
        )
        # Record the payment honestly: paid grows by the amount, the agreed fee
        # (income) is NOT bumped to absorb it. Overpayment is now possible and
        # debt stops being forced to zero (see recalculate_case_debt).
        case.paid_amount = case.paid_amount + payment.amount
        case.finance_comment = comment or case.finance_comment
        history.insert(0, {"date": date_value(timezone.localdate()), "text": f"Додано надходження: {title} на {money(payment.amount):,.0f} грн."})
        case.history = history
        recalculate_case_debt(case)
        return {"operation": serialize_finance_payment(payment), "case": serialize_case(case)}

    if action == "expense" or operation_type == "Витрата":
        expense = Expense.objects.create(
            case=case,
            client=case.client,
            category=title,
            amount=amount,
            spent_at=date,
            comment=comment,
        )
        history.insert(0, {"date": date_value(timezone.localdate()), "text": f"Додано витрату: {title} на {money(expense.amount):,.0f} грн."})
        case.finance_comment = comment or case.finance_comment
        case.history = history
        case.save(update_fields=["finance_comment", "history"])
        return {"operation": serialize_finance_expense(expense), "case": serialize_case(case)}

    if action == "invoice" or operation_type == "Рахунок":
        invoice = Invoice.objects.create(
            case=case,
            client=case.client,
            number=next_invoice_number(),
            amount=amount,
            issued_at=date,
            due_at=document_due or date,
            status=status,
        )
        document = create_finance_document(
            case,
            title,
            "Рахунок",
            status or "Виставлено",
            amount,
            date,
            comment,
            document_number=document_number or invoice.number,
            document_due=document_due or date,
            template=document_template,
            finance_link_number=invoice.number,
        )
        case.income_amount = case.income_amount + invoice.amount
        case.finance_comment = comment or case.finance_comment
        history.insert(0, {"date": date_value(timezone.localdate()), "text": f"Виставлено рахунок: {invoice.number} на {money(invoice.amount):,.0f} грн."})
        case.history = history
        recalculate_case_debt(case)
        operation_payload = serialize_finance_invoice(invoice)
        operation_payload["documentId"] = document.id
        return {"operation": operation_payload, "document": serialize_document(document), "case": serialize_case(case)}

    if action == "act" or operation_type == "Акт":
        document = create_finance_document(
            case,
            title,
            "Акт",
            status or "Чернетка",
            amount,
            date,
            comment,
            document_number=document_number,
            work_period=work_period,
            template=document_template,
        )
        history.insert(0, {"date": date_value(timezone.localdate()), "text": f"Створено акт: {document.title}."})
        case.finance_comment = comment or case.finance_comment
        case.history = history
        case.save(update_fields=["finance_comment", "history"])
        return {"operation": serialize_finance_act(document), "document": serialize_document(document), "case": serialize_case(case)}

    raise Http404("Unsupported finance operation")


def delete_finance_operation(operation_id):
    prefix, _, raw_id = str(operation_id).partition("-")
    if not raw_id:
        raise Http404("Finance operation not found")
    if prefix == "payment":
        item = Payment.objects.select_related("case").get(pk=raw_id)
        case = item.case
        case.paid_amount = max(case.paid_amount - item.amount, 0)
        item.delete()
        recalculate_case_debt(case)
        return
    if prefix == "expense":
        Expense.objects.get(pk=raw_id).delete()
        return
    if prefix == "invoice":
        item = Invoice.objects.select_related("case").filter(pk=raw_id).first()
        if not item:
            CaseDocument.objects.get(pk=raw_id, document_type="Рахунок", folder="Фінансові документи").delete()
            return
        case = item.case
        for document in finance_invoice_documents(item):
            document.delete()
        # Drop the invoice from the agreed fee without clamping to paid — if that
        # leaves paid > income, recalculate_case_debt surfaces it as overpayment.
        case.income_amount = max(case.income_amount - item.amount, 0)
        item.delete()
        recalculate_case_debt(case)
        return
    if prefix == "document":
        CaseDocument.objects.get(pk=raw_id, document_type="Акт", folder="Фінансові документи").delete()
        return
    raise Http404("Finance operation not found")


def finance_operation_case(operation_id):
    prefix, _, raw_id = str(operation_id).partition("-")
    if not raw_id:
        raise Http404("Finance operation not found")
    if prefix == "payment":
        return Payment.objects.select_related("case").get(pk=raw_id).case
    if prefix == "expense":
        return Expense.objects.select_related("case").get(pk=raw_id).case
    if prefix == "invoice":
        try:
            return Invoice.objects.select_related("case").get(pk=raw_id).case
        except Invoice.DoesNotExist:
            document = CaseDocument.objects.select_related("case").filter(pk=raw_id, document_type="Рахунок", folder="Фінансові документи").first()
            if document:
                return document.case
            raise
    if prefix == "document":
        return CaseDocument.objects.select_related("case").get(pk=raw_id, document_type="Акт", folder="Фінансові документи").case
    raise Http404("Finance operation not found")


def money(value):
    return float(value or 0)


def date_value(value):
    return value.isoformat() if value else ""


def datetime_value(value):
    return value.isoformat() if value else ""


def user_name(user):
    if not user:
        return ""
    return user.get_full_name() or user.username


def serialize_client(item):
    return {
        "id": item.id,
        "name": item.full_name,
        "clientType": item.client_type,
        "phone": item.phone,
        "email": item.email,
        "address": item.address,
        "telegram": item.telegram_connected,
        "telegramUsername": item.telegram_username,
        "photoUrl": item.photo_url,
        "showPhoto": item.show_photo,
        "request": item.request_summary,
        "status": item.status,
        "source": item.source,
        "manager": user_name(item.responsible),
        "consent": item.consent_to_marketing,
        "risk": item.risk_level,
        "nextAction": item.next_action,
        "notes": item.notes,
        "added": date_value(item.added_at),
        "lastContact": date_value(item.last_contact_at),
        "communications": [serialize_client_communication(row) for row in item.communications.all()],
        "casesCount": item.cases.count(),
    }


def serialize_client_communication(row):
    return {
        "id": row.id,
        "clientId": row.client_id,
        "date": date_value(row.date),
        "channel": row.channel,
        "title": row.title,
        "status": row.status,
        "author": user_name(row.author),
        "caseId": row.case.number if row.case else "",
    }


def serialize_document(item, request=None):
    return {
        "id": item.id,
        "documentId": item.id,
        "caseId": item.case.number if item.case else "",
        "name": item.title,
        "type": item.document_type,
        "folder": item.folder,
        "status": item.status,
        "submitted": date_value(item.submitted_at),
        "responseDue": date_value(item.response_due_at),
        "url": item.external_url,
        "fileUrl": document_file_url(request, item),
        "fileName": os.path.basename(item.file.name) if item.file else "",
        "onlyOfficeCallbackUrl": document_callback_url(request, item),
        "source": document_source_label(item),
        "responsible": item.responsible_name,
        "comment": item.comment,
        "content": item.content,
        "history": item.history,
    }


def document_source_label(item):
    external_url = item.external_url or ""
    haystack = " ".join([
        item.title or "",
        item.comment or "",
        external_url,
        " ".join(str(row.get("text", "")) for row in (item.history or []) if isinstance(row, dict)),
    ]).lower()
    if "docs.google" in external_url or "drive.google" in external_url or "google" in haystack:
        return "Google Docs"
    if "комп" in haystack or "computer" in haystack or "ноутбук" in haystack:
        return "Комп'ютер"
    if item.file:
        return "CRM файл"
    if external_url:
        return "Зовнішнє посилання"
    return "CRM"


def serialize_task(item):
    due_local = timezone.localtime(item.due_at) if item.due_at else None
    planner_local = timezone.localtime(item.planner_at) if item.planner_at else None
    return {
        "id": item.id,
        "title": item.title,
        "caseId": item.case.number if item.case else "",
        "clientId": item.client_id,
        "responsible": user_name(item.responsible),
        "due": datetime_value(due_local),
        "priority": item.priority,
        "status": item.status,
        "source": item.source,
        "description": item.description,
        "comment": item.comment,
        "coexecutors": item.coexecutors,
        "showInCalendar": item.show_in_calendar,
        "plannerManual": item.planner_manual,
        "plannerImportant": item.planner_important,
        "plannerAt": datetime_value(planner_local),
        "reminderEnabled": item.reminder_enabled,
        "reminderBefore": item.reminder_before,
        "reminderChannel": item.reminder_channel,
        "subtasks": item.subtasks,
        "comments": item.comments,
        "history": item.history,
    }


def serialize_case_member(item):
    return {
        "id": item.id,
        "userId": item.user_id,
        "name": user_name(item.user),
        "email": item.user.email,
        "role": item.get_role_display(),
        "roleKey": item.role,
        "canEdit": item.can_edit,
        "photo": profile_for_user(item.user).photo_label or initials_from_name(user_name(item.user)),
    }


def serialize_case(item, include_finance=True):
    finance_payload = {
        "income": money(item.income_amount),
        "paid": money(item.paid_amount),
        "debt": money(item.debt_amount),
        "overpaid": max(money(item.paid_amount) - money(item.income_amount), 0),
        "firstPaymentDate": date_value(item.first_payment_at),
        "nextPaymentDue": date_value(item.next_payment_due_at),
        "financeComment": item.finance_comment,
    } if include_finance else {
        "income": 0,
        "paid": 0,
        "debt": 0,
        "overpaid": 0,
        "firstPaymentDate": "",
        "nextPaymentDue": "",
        "financeComment": "",
    }
    return {
        "id": item.number,
        "clientId": item.client_id,
        "client": item.client.full_name,
        "title": item.title,
        "type": item.practice_area,
        "stage": item.stage,
        "status": item.status,
        "priority": item.priority,
        "responsible": user_name(item.responsible),
        "court": item.court_or_authority,
        "authorityType": item.authority_type,
        "authorityAddress": item.authority_address,
        "authorityContact": item.authority_contact,
        "authorityEmail": item.authority_email,
        "parties": item.parties or [],
        "opened": date_value(item.opened_at),
        "deadline": date_value(item.deadline_at),
        **finance_payload,
        "description": item.description,
        "history": item.history,
        "proceduralActions": item.procedural_actions or [],
        "folders": item.document_folders or [],
        "teamMembers": [serialize_case_member(member) for member in item.team_members.select_related("user", "user__crm_profile").all()],
        "documents": [serialize_document(document) for document in item.documents.all()],
        "tasks": [serialize_task(task) for task in item.tasks.all()],
        "documentsCount": item.documents.count(),
        "tasksCount": item.tasks.count(),
        "eventsCount": item.events.count(),
    }


def serialize_event(item):
    starts_local = timezone.localtime(item.starts_at) if item.starts_at else None
    ends_local = timezone.localtime(item.ends_at) if item.ends_at else None
    return {
        "id": item.id,
        "title": item.title,
        "type": item.event_type,
        "date": date_value(starts_local.date()) if starts_local else "",
        "time": starts_local.strftime("%H:%M") if starts_local else "",
        "endTime": ends_local.strftime("%H:%M") if ends_local else "",
        "startsAt": datetime_value(item.starts_at),
        "endsAt": datetime_value(item.ends_at),
        "clientId": item.client_id,
        "caseId": item.case.number if item.case else "",
        "authority": item.authority,
        "location": item.location,
        "responsible": user_name(item.responsible),
        "description": item.description,
        "recurrence": item.recurrence,
        "reminderEnabled": bool(item.reminder_channels),
        "reminderBefore": item.reminder_before,
        "reminderChannels": item.reminder_channels,
        "reminderRecipients": item.reminder_recipients,
        "reminderLog": item.reminder_log,
        "proceduralAction": item.procedural_action,
        "status": item.status,
    }


def finance_summary_payload(cases_queryset=None):
    cases = cases_queryset if cases_queryset is not None else Case.objects.all()
    documents = CaseDocument.objects if cases_queryset is None else CaseDocument.objects.filter(case__in=cases_queryset)
    tasks = Task.objects if cases_queryset is None else Task.objects.filter(case__in=cases_queryset)
    totals = cases.aggregate(
        income=Sum("income_amount"),
        paid=Sum("paid_amount"),
        debt=Sum("debt_amount"),
    )
    return {
        "income": money(totals["income"]),
        "paid": money(totals["paid"]),
        "debt": money(totals["debt"]),
        "activeCases": cases.exclude(status__in=["Закрито", "Завершено", "Архів"]).count(),
        "documents": documents.count(),
        "tasks": tasks.count(),
    }


def empty_finance_summary_payload():
    return {
        "income": 0,
        "paid": 0,
        "debt": 0,
        "activeCases": 0,
        "documents": 0,
        "tasks": 0,
    }


def demo_data_status_payload():
    counts = demo_data_counts()
    return {
        "enabled": any(counts.values()),
        "counts": counts,
        "total": sum(counts.values()),
    }


def crm_settings_instance():
    settings, _created = CRMSettings.objects.get_or_create(key="global")
    return settings


def mask_secret(value):
    """Show a secret is set without exposing it: sk-ant-…1234 (masked)."""
    value = str(value or "")
    if not value:
        return ""
    tail = value[-4:] if len(value) >= 4 else ""
    return f"sk-ant-••••••{tail}"


def serialize_crm_settings(settings=None):
    settings = settings or crm_settings_instance()
    integration_settings = clean_nested_string_map(settings.integration_settings, CRMSettings.DEFAULT_INTEGRATION_SETTINGS)
    integration_settings["ONLYOFFICE"] = {
        **integration_settings.get("ONLYOFFICE", {}),
        **onlyoffice_settings(),
    }
    # Never send the raw Anthropic key to the browser — mask it.
    ai_settings = integration_settings.get("AI", {})
    if ai_settings.get("apiKey"):
        integration_settings["AI"] = {**ai_settings, "apiKey": mask_secret(ai_settings["apiKey"])}
    return {
        "bureau": clean_string_map(settings.bureau, CRMSettings.DEFAULT_BUREAU, {"logo": 200000}),
        "integrations": clean_bool_map(settings.integrations, CRMSettings.DEFAULT_INTEGRATIONS),
        "integrationSettings": integration_settings,
        "notifications": clean_bool_map(settings.notifications, CRMSettings.DEFAULT_NOTIFICATIONS),
        "documentArchiveFolders": settings.document_archive_folders or [],
    }


# Integration credentials. Only the administrator's settings screen needs them; everyone
# else still gets the non-secret fields (e.g. the ONLYOFFICE server URL that loads the editor).
SECRET_INTEGRATION_FIELDS = {
    "Telegram": ("botToken",),
    "SMS": ("apiKey",),
    "Е-підпис": ("apiToken",),
    "ONLYOFFICE": ("jwtSecret",),
}


def without_integration_secrets(payload):
    integration_settings = {name: dict(values) for name, values in (payload.get("integrationSettings") or {}).items()}
    for name, fields in SECRET_INTEGRATION_FIELDS.items():
        for field in fields:
            if field in integration_settings.get(name, {}):
                integration_settings[name][field] = ""
    return {**payload, "integrationSettings": integration_settings}


def mailing_provider_status_payload():
    settings = serialize_crm_settings()
    return {
        "provider": "mock",
        "channels": provider_status_payload(settings["integrations"], settings["integrationSettings"]),
    }


def apply_crm_settings_payload(settings, payload):
    settings.bureau = clean_string_map(payload.get("bureau"), CRMSettings.DEFAULT_BUREAU, {"logo": 200000})
    settings.integrations = clean_bool_map(payload.get("integrations"), CRMSettings.DEFAULT_INTEGRATIONS)
    cleaned = clean_nested_string_map(payload.get("integrationSettings"), CRMSettings.DEFAULT_INTEGRATION_SETTINGS)
    # The AI key is masked in responses — if the admin didn't change it (value still
    # contains the mask), keep the existing raw key instead of overwriting it.
    incoming_key = str(cleaned.get("AI", {}).get("apiKey") or "")
    if "•" in incoming_key:
        existing_key = str((settings.integration_settings or {}).get("AI", {}).get("apiKey") or "")
        cleaned.setdefault("AI", {})["apiKey"] = existing_key
    settings.integration_settings = cleaned
    settings.notifications = clean_bool_map(payload.get("notifications"), CRMSettings.DEFAULT_NOTIFICATIONS)
    settings.save(update_fields=["bureau", "integrations", "integration_settings", "notifications", "updated_at"])
    return settings


MAILING_CHANNELS = ("Telegram", "SMS", "Email")
DEFAULT_AUTOMATION_RULES = (
    {
        "title": "Напоминание за день до события",
        "description": "Автоматически отправлять клиенту напоминание за 24 часа до события в календаре.",
        "channel": "Telegram",
        "enabled": True,
    },
    {
        "title": "Поздравление с днём рождения",
        "description": "Отправлять персональное поздравление клиентам с заполненной датой рождения.",
        "channel": "SMS",
        "enabled": False,
    },
    {
        "title": "Пропускать отписанных клиентов",
        "description": "Исключать клиентов без согласия на информационные сообщения из любых рассылок.",
        "channel": "Все каналы",
        "enabled": True,
    },
)
MAILING_STATUS_LABELS = {
    Campaign.Status.DRAFT: "Готова к отправке",
    Campaign.Status.PLANNED: "Запланирована",
    Campaign.Status.SENDING: "Відправляється",
    Campaign.Status.SENT: "Відправлено",
    Campaign.Status.PARTIAL: "Частично отправлено",
    Campaign.Status.ERROR: "Помилка",
    Campaign.Status.CANCELLED: "Скасована",
}


def mailing_channels_payload(value):
    if isinstance(value, dict):
        return {channel: bool(value.get(channel)) for channel in MAILING_CHANNELS}
    if isinstance(value, list):
        selected = set(value)
        return {channel: channel in selected for channel in MAILING_CHANNELS}
    return {channel: False for channel in MAILING_CHANNELS}


def mailing_status_from_label(label, send_mode="now"):
    label = str(label or "").strip()
    if label == "Запланирована" or send_mode == "later":
        return Campaign.Status.PLANNED
    if label in ("Тест отправлен", "Відправлено", "Отправлено"):
        return Campaign.Status.SENT
    if label in ("Помилка", "Ошибка"):
        return Campaign.Status.ERROR
    return Campaign.Status.DRAFT


def scheduled_at_from_payload(data):
    if data.get("sendMode") != "later":
        return None
    if data.get("scheduleDate"):
        return parse_datetime(f"{data.get('scheduleDate')} {data.get('scheduleTime') or '09:00'}")
    return parse_datetime(data.get("scheduledAt"))


def serialize_mailing_template(item):
    return {
        "id": item.id,
        "title": item.title,
        "type": item.category,
        "text": item.body,
        "createdAt": datetime_value(item.created_at),
    }


def upsert_mailing_template(data, item=None):
    item = item or MessageTemplate()
    item.title = str(data.get("title") or item.title or "Шаблон розсилки").strip()[:255]
    item.category = str(data.get("type") or data.get("category") or item.category or "Telegram").strip()[:128]
    item.body = str(data.get("text") or data.get("body") or item.body or "").strip()
    item.save()
    return item


def campaign_channels_record(data):
    channels = mailing_channels_payload(data.get("channels"))
    return {
        **channels,
        "__meta": str(data.get("meta") or "").strip()[:500],
        "__statusLabel": str(data.get("status") or "").strip()[:128],
        "__sendMode": str(data.get("sendMode") or "now").strip()[:32],
        "__scheduleDate": str(data.get("scheduleDate") or "").strip()[:32],
        "__scheduleTime": str(data.get("scheduleTime") or "").strip()[:16],
        "__recipientMode": str(data.get("recipientMode") or "segment").strip()[:32],
        "__manualClientIds": [int(client_id) for client_id in data.get("manualClientIds") or [] if str(client_id).isdigit()],
        "__filters": [str(value)[:255] for value in data.get("filters") or []],
        "__recipientCount": int(data.get("recipientCount") or 0),
    }


def campaign_status_label(item):
    channels = item.channels if isinstance(item.channels, dict) else {}
    return channels.get("__statusLabel") or MAILING_STATUS_LABELS.get(item.status, item.get_status_display())


def campaign_meta(item):
    channels = item.channels if isinstance(item.channels, dict) else {}
    if channels.get("__meta"):
        return channels["__meta"]
    enabled_channels = [name for name, enabled in mailing_channels_payload(item.channels).items() if enabled]
    scheduled = item.scheduled_at.strftime("%d.%m.%Y %H:%M") if item.scheduled_at else "сейчас"
    return f"{' + '.join(enabled_channels) or 'Каналы не выбраны'} · {scheduled}"


DELIVERY_STATUS_LABELS = {
    "pending": "Ожидает",
    "queued": "В очереди",
    "sent": "Отправлено",
    "delivered": "Доставлено",
    "error": "Ошибка",
}


def serialize_message_delivery(item):
    return {
        "id": item.id,
        "clientId": item.client_id,
        "client": item.client.full_name if item.client else "",
        "channel": item.channel,
        "status": item.status,
        "statusLabel": DELIVERY_STATUS_LABELS.get(item.status, item.status),
        "error": item.error,
        "provider": (item.campaign.channels if isinstance(item.campaign.channels, dict) else {}).get("__provider", "mock"),
        "sentAt": datetime_value(item.sent_at),
        "deliveredAt": datetime_value(item.delivered_at),
    }


def campaign_delivery_stats(item):
    stats = {
        "total": 0,
        "pending": 0,
        "queued": 0,
        "sent": 0,
        "delivered": 0,
        "error": 0,
        "byChannel": {channel: 0 for channel in MAILING_CHANNELS},
    }
    for delivery in MessageDelivery.objects.filter(campaign=item):
        stats["total"] += 1
        stats[delivery.status] = stats.get(delivery.status, 0) + 1
        if delivery.channel in stats["byChannel"]:
            stats["byChannel"][delivery.channel] += 1
    return stats


def serialize_mailing_campaign(item):
    channels = item.channels if isinstance(item.channels, dict) else {}
    schedule_date = date_value(item.scheduled_at.date()) if item.scheduled_at else channels.get("__scheduleDate", "")
    schedule_time = item.scheduled_at.strftime("%H:%M") if item.scheduled_at else channels.get("__scheduleTime", "")
    deliveries = list(item.deliveries.select_related("client").order_by("client__full_name", "channel")[:30])
    return {
        "id": item.id,
        "title": item.title,
        "status": campaign_status_label(item),
        "meta": campaign_meta(item),
        "createdAt": datetime_value(item.created_at),
        "text": item.body,
        "channels": mailing_channels_payload(item.channels),
        "sendMode": channels.get("__sendMode") or ("later" if item.scheduled_at else "now"),
        "scheduleDate": schedule_date,
        "scheduleTime": schedule_time,
        "recipientMode": channels.get("__recipientMode") or "segment",
        "manualClientIds": channels.get("__manualClientIds") or [],
        "filters": channels.get("__filters") or [],
        "recipientCount": channels.get("__recipientCount") or campaign_delivery_stats(item)["total"],
        "deliveryStats": campaign_delivery_stats(item),
        "deliveries": [serialize_message_delivery(delivery) for delivery in deliveries],
        "imageUrl": item.image.url if item.image else "",
        "imageName": os.path.basename(item.image.name) if item.image else "",
    }


def ensure_default_automation_rules():
    if AutomationRule.objects.exists():
        return
    for position, rule in enumerate(DEFAULT_AUTOMATION_RULES):
        AutomationRule.objects.create(position=position, is_demo=True, **rule)


def serialize_automation_rule(item):
    return {
        "id": item.id,
        "title": item.title,
        "description": item.description,
        "channel": item.channel,
        "enabled": item.enabled,
        "position": item.position,
    }


def upsert_automation_rule(data, item=None):
    item = item or AutomationRule()
    item.title = str(data.get("title") or item.title or "Правило автоматизації").strip()[:255]
    item.description = str(data.get("description") or item.description or "").strip()
    item.channel = str(data.get("channel") or item.channel or "Telegram").strip()[:64]
    item.enabled = bool(data.get("enabled", item.enabled))
    item.position = int(data.get("position", item.position or 0) or 0)
    item.save()
    return item


def delivery_channel_available(client, channel):
    if channel == "Telegram":
        return client.telegram_connected or bool(client.telegram_username or client.telegram_chat_id)
    if channel == "SMS":
        return bool(client.phone)
    if channel == "Email":
        return bool(client.email)
    return False


def status_values_for_filter(filter_text):
    source = filter_text.casefold()
    values = []
    if "нов" in source:
        values.extend(["new", "Новий", "Новый"])
    if "актив" in source:
        values.extend(["active", "Активний", "Активный"])
    if "пост" in source:
        values.extend(["regular", "Постійний клієнт", "Постоянный"])
    if "не турб" in source:
        values.extend(["do_not_contact", "Не турбувати"])
    return values


def campaign_recipient_queryset(data, base_queryset=None):
    # Recipients must never escape the requesting user's client scope: a user granted
    # manage_mailings via custom module_permissions is not necessarily an admin, so
    # "all"/"segment"/"manual" modes are resolved against the caller's accessible clients,
    # not the whole client table (prevents enumerating/targeting clients out of scope).
    mode = data.get("recipientMode") or "segment"
    base = base_queryset if base_queryset is not None else Client.objects.all()
    queryset = base.exclude(status__in=["do_not_contact", "Не турбувати"])
    if mode == "manual":
        ids = [int(client_id) for client_id in data.get("manualClientIds") or [] if str(client_id).isdigit()]
        return queryset.filter(pk__in=ids)
    if mode == "all":
        return queryset
    for filter_text in data.get("filters") or []:
        if "Telegram: Подключен" in filter_text:
            queryset = queryset.filter(telegram_connected=True)
        if "SMS: Доступен" in filter_text:
            queryset = queryset.exclude(phone="")
        if "Email: Заполнен" in filter_text:
            queryset = queryset.exclude(email="")
        if "Есть согласие" in filter_text:
            queryset = queryset.filter(consent_to_marketing=True)
        status_values = status_values_for_filter(filter_text) if "Статус клиента" in filter_text else []
        if status_values:
            queryset = queryset.filter(status__in=status_values)
    return queryset


def sync_campaign_deliveries(item, data, recipient_scope=None):
    if campaign_status_label(item) == "Тест отправлен":
        item.deliveries.all().delete()
        return
    enabled_channels = [channel for channel, enabled in mailing_channels_payload(item.channels).items() if enabled]
    recipients = list(campaign_recipient_queryset(data, recipient_scope).order_by("full_name", "id"))
    item.deliveries.all().delete()
    rows = []
    queued_status = "pending" if item.status == Campaign.Status.PLANNED else "queued"
    for client in recipients:
        for channel in enabled_channels:
            available = delivery_channel_available(client, channel)
            rows.append(MessageDelivery(
                campaign=item,
                client=client,
                channel=channel,
                status=queued_status if available else "error",
                error="" if available else "Немає контакту для цього каналу.",
            ))
    if rows:
        MessageDelivery.objects.bulk_create(rows)


def update_message_delivery(data, item):
    status = str(data.get("status") or item.status or "queued").strip()
    if status not in DELIVERY_STATUS_LABELS:
        status = "queued"
    now = timezone.now()
    item.status = status
    item.error = str(data.get("error") or ("Помилка доставки." if status == "error" else "")).strip()[:500]
    if status in ("sent", "delivered") and not item.sent_at:
        item.sent_at = now
    if status == "delivered" and not item.delivered_at:
        item.delivered_at = now
    if status in ("pending", "queued"):
        item.error = ""
        item.sent_at = None
        item.delivered_at = None
    item.save(update_fields=["status", "error", "sent_at", "delivered_at"])
    return item


def refresh_campaign_status_from_deliveries(item):
    stats = campaign_delivery_stats(item)
    channels = item.channels if isinstance(item.channels, dict) else {}
    if stats["total"] and not stats["pending"] and not stats["queued"]:
        if stats["error"]:
            item.status = Campaign.Status.PARTIAL if stats["sent"] or stats["delivered"] else Campaign.Status.ERROR
            channels["__statusLabel"] = "Частично отправлено" if item.status == Campaign.Status.PARTIAL else "Помилка"
        else:
            item.status = Campaign.Status.SENT
            channels["__statusLabel"] = "Відправлено"
    item.channels = channels
    item.save(update_fields=["status", "channels"])
    return item


def send_campaign_deliveries(item):
    now = timezone.now()
    queryset = item.deliveries.filter(status__in=["pending", "queued"]).select_related("client")
    settings = serialize_crm_settings()
    integrations = settings["integrations"]
    integration_settings = settings["integrationSettings"]
    channels = item.channels if isinstance(item.channels, dict) else {}
    channels["__provider"] = "mock"
    item.channels = channels
    item.save(update_fields=["channels"])
    sent_count = 0
    for delivery in queryset:
        result = send_delivery_with_provider(delivery, integrations, integration_settings)
        if not result.ok:
            delivery.status = result.status
            delivery.error = result.error
            delivery.save(update_fields=["status", "error"])
            continue
        delivery.status = result.status
        delivery.error = ""
        delivery.sent_at = now
        delivery.save(update_fields=["status", "error", "sent_at"])
        sent_count += 1
    refresh_campaign_status_from_deliveries(item)
    return sent_count


CAMPAIGN_IMAGE_MAX_BYTES = 5 * 1024 * 1024  # cap the attached picture to avoid storing huge blobs
CAMPAIGN_IMAGE_EXTENSIONS = {
    "image/png": "png", "image/jpeg": "jpg", "image/jpg": "jpg",
    "image/gif": "gif", "image/webp": "webp",
}


def save_campaign_image(item, data_url):
    """Persist the mailing picture sent from the browser as a base64 data URL.
    An empty value clears the existing image; a non-data-URL value is ignored."""
    data_url = str(data_url or "")
    if not data_url:
        if item.image:
            item.image.delete(save=False)
            item.image = ""
            item.save(update_fields=["image"])
        return
    if not data_url.startswith("data:"):
        return
    try:
        header, b64 = data_url.split(",", 1)
        mime = header[5:].split(";")[0].strip().lower()
        raw = base64.b64decode(b64)
    except (ValueError, binascii.Error):
        return
    if not raw or len(raw) > CAMPAIGN_IMAGE_MAX_BYTES:
        return
    ext = CAMPAIGN_IMAGE_EXTENSIONS.get(mime, "png")
    item.image.save(f"campaign-{item.pk}.{ext}", ContentFile(raw), save=True)


def upsert_mailing_campaign(data, item=None, author=None, recipient_scope=None):
    item = item or Campaign()
    send_mode = str(data.get("sendMode") or "now")
    status = mailing_status_from_label(data.get("status"), send_mode)
    item.title = str(data.get("title") or item.title or "Розсилка").strip()[:255]
    item.body = str(data.get("text") or data.get("body") or item.body or "").strip()
    item.channels = campaign_channels_record({**data, "status": data.get("status") or MAILING_STATUS_LABELS.get(status)})
    item.author = author or item.author
    item.scheduled_at = scheduled_at_from_payload(data)
    item.status = status
    item.save()
    if "imageDataUrl" in data:
        save_campaign_image(item, data.get("imageDataUrl"))
    sync_campaign_deliveries(item, data, recipient_scope)
    return item


def mailing_payload():
    ensure_default_automation_rules()
    return {
        "templates": [serialize_mailing_template(item) for item in MessageTemplate.objects.order_by("-created_at", "-id")],
        "campaigns": [serialize_mailing_campaign(item) for item in Campaign.objects.prefetch_related("deliveries__client").order_by("-created_at", "-id")],
        "automationRules": [serialize_automation_rule(item) for item in AutomationRule.objects.order_by("position", "id")],
    }


def clear_crm_business_data():
    clear_demo_business_data()


SNAPSHOT_LIST_KEYS = ("clients", "cases", "events")


def snapshot_list(snapshot, key):
    value = snapshot.get(key)
    return value if isinstance(value, list) else []


def validate_snapshot_payload(snapshot):
    if not isinstance(snapshot, dict):
        return "JSON-копія має бути об'єктом."
    missing = [key for key in SNAPSHOT_LIST_KEYS if not isinstance(snapshot.get(key), list)]
    if missing:
        return f"У копії немає базових розділів: {', '.join(missing)}."
    return ""


def existing_or_none(model, raw_id):
    if raw_id in (None, ""):
        return None
    try:
        return model.objects.filter(pk=int(raw_id)).first()
    except (TypeError, ValueError):
        return None


def mark_as_real(item):
    if item and hasattr(item, "is_demo") and item.is_demo:
        item.is_demo = False
        item.save(update_fields=["is_demo"])


def snapshot_nested_rows(snapshot, top_level_key, nested_key):
    rows = []
    seen = set()
    for item in [*snapshot_list(snapshot, top_level_key), *[
        row
        for case in snapshot_list(snapshot, "cases")
        for row in (case.get(nested_key) if isinstance(case, dict) and isinstance(case.get(nested_key), list) else [])
    ]]:
        if not isinstance(item, dict):
            continue
        marker = item.get("id") or item.get("documentId") or f"{item.get('caseId')}::{item.get('title') or item.get('name')}"
        if marker in seen:
            continue
        seen.add(marker)
        rows.append(item)
    return rows


def import_snapshot_payload(snapshot):
    error = validate_snapshot_payload(snapshot)
    if error:
        return {"error": error}

    summary = {
        "clients": 0,
        "cases": 0,
        "tasks": 0,
        "documents": 0,
        "events": 0,
        "settingsUsers": 0,
        "mailingTemplates": 0,
        "mailingCampaigns": 0,
        "automationRules": 0,
        "settings": 0,
        "skipped": [],
    }
    client_id_map = {}

    with transaction.atomic():
        settings_payload = snapshot.get("settings") if isinstance(snapshot.get("settings"), dict) else {}
        if any(key in snapshot for key in ("bureauSettings", "settingsIntegrations", "settingsIntegrationSettings", "settingsNotifications")) or settings_payload:
            apply_crm_settings_payload(crm_settings_instance(), {
                "bureau": snapshot.get("bureauSettings") or settings_payload.get("bureau") or {},
                "integrations": snapshot.get("settingsIntegrations") or settings_payload.get("integrations") or {},
                "integrationSettings": snapshot.get("settingsIntegrationSettings") or settings_payload.get("integrationSettings") or {},
                "notifications": snapshot.get("settingsNotifications") or settings_payload.get("notifications") or {},
            })
            summary["settings"] = 1

        for data in snapshot_list(snapshot, "clients"):
            if not isinstance(data, dict) or not data.get("name"):
                continue
            client = existing_or_none(Client, data.get("id"))
            if not client and data.get("email"):
                client = Client.objects.filter(email=str(data.get("email")).strip().lower()).first()
            if not client and data.get("phone"):
                client = Client.objects.filter(phone=str(data.get("phone")).strip()).first()
            client = upsert_client(data, client)
            mark_as_real(client)
            client_id_map[str(data.get("id"))] = client.id
            summary["clients"] += 1

        for data in snapshot_list(snapshot, "cases"):
            if not isinstance(data, dict) or not (data.get("id") or data.get("number")):
                continue
            payload = dict(data)
            old_client_id = str(payload.get("clientId") or "")
            if old_client_id in client_id_map:
                payload["clientId"] = client_id_map[old_client_id]
            case = Case.objects.filter(number=payload.get("id") or payload.get("number")).first()
            try:
                case = upsert_case(payload, case)
            except (Http404, CaseNumberInUse) as exc:
                summary["skipped"].append({"section": "cases", "id": payload.get("id"), "reason": str(exc)})
                continue
            mark_as_real(case)
            summary["cases"] += 1

        for data in snapshot_list(snapshot, "settingsUsers"):
            if not isinstance(data, dict) or not data.get("email"):
                continue
            user = existing_or_none(get_user_model(), data.get("id")) or get_user_model().objects.filter(email=str(data.get("email")).strip().lower()).first()
            upsert_system_user({**data, "password": ""}, user=user)
            summary["settingsUsers"] += 1

        for data in snapshot_nested_rows(snapshot, "tasks", "tasks"):
            if not isinstance(data, dict) or not data.get("caseId") or not data.get("title"):
                continue
            payload = dict(data)
            old_client_id = str(payload.get("clientId") or "")
            if old_client_id in client_id_map:
                payload["clientId"] = client_id_map[old_client_id]
            task = existing_or_none(Task, payload.get("id")) or Task.objects.filter(case__number=payload.get("caseId"), title=payload.get("title")).first()
            try:
                task = upsert_task(payload, task)
            except Http404 as exc:
                summary["skipped"].append({"section": "tasks", "id": payload.get("id"), "reason": str(exc)})
                continue
            mark_as_real(task)
            summary["tasks"] += 1

        for data in snapshot_nested_rows(snapshot, "documents", "documents"):
            if not isinstance(data, dict) or not data.get("caseId") or not data.get("name"):
                continue
            document = existing_or_none(CaseDocument, data.get("documentId") or data.get("id")) or CaseDocument.objects.filter(
                case__number=data.get("caseId"),
                title=data.get("name"),
                folder=data.get("folder") or "Процесуальні документи",
            ).first()
            try:
                document = upsert_document(data, document)
            except Http404 as exc:
                summary["skipped"].append({"section": "documents", "id": data.get("id"), "reason": str(exc)})
                continue
            mark_as_real(document)
            summary["documents"] += 1

        for data in snapshot_list(snapshot, "events"):
            if not isinstance(data, dict) or not data.get("title"):
                continue
            payload = dict(data)
            old_client_id = str(payload.get("clientId") or "")
            if old_client_id in client_id_map:
                payload["clientId"] = client_id_map[old_client_id]
            event = existing_or_none(CalendarEvent, payload.get("id")) or CalendarEvent.objects.filter(
                case__number=payload.get("caseId") or "",
                title=payload.get("title"),
                starts_at=parse_datetime(payload.get("startsAt") or f"{payload.get('date') or ''} {payload.get('time') or '09:00'}"),
            ).first()
            try:
                event = upsert_event(payload, event)
            except Http404 as exc:
                summary["skipped"].append({"section": "events", "id": payload.get("id"), "reason": str(exc)})
                continue
            mark_as_real(event)
            summary["events"] += 1

        mailing = snapshot.get("mailing") if isinstance(snapshot.get("mailing"), dict) else {}
        for data in mailing.get("templates") or []:
            if not isinstance(data, dict):
                continue
            item = existing_or_none(MessageTemplate, data.get("id")) or MessageTemplate.objects.filter(title=data.get("title"), category=data.get("type")).first()
            upsert_mailing_template(data, item)
            summary["mailingTemplates"] += 1
        for data in mailing.get("campaigns") or []:
            if not isinstance(data, dict):
                continue
            item = existing_or_none(Campaign, data.get("id")) or Campaign.objects.filter(title=data.get("title"), body=data.get("text") or data.get("body")).first()
            upsert_mailing_campaign(data, item)
            summary["mailingCampaigns"] += 1
        for data in mailing.get("automationRules") or []:
            if not isinstance(data, dict):
                continue
            item = existing_or_none(AutomationRule, data.get("id")) or AutomationRule.objects.filter(title=data.get("title")).first()
            upsert_automation_rule(data, item)
            summary["automationRules"] += 1

    return {"summary": summary}


def require_demo_admin(request):
    user = current_demo_user(request)
    profile = profile_for_user(user) if user else None
    if not profile or profile.role != "admin":
        return json_response({"error": "Forbidden", "message": "Демо-даними може керувати тільки адміністратор."}, status=403)
    return None


def permissions_for_user(user):
    profile = profile_for_user(user) if user else None
    if profile and profile.module_permissions:
        permissions = set(sanitize_permission_keys(profile.module_permissions))
    else:
        permissions = set(ROLE_PERMISSIONS.get(profile.role if profile else "", set()))
    # An administrator always works with the whole base, whatever tiles are ticked.
    if profile and profile.role == "admin":
        permissions.add("view_all_cases")
    return permissions


def sanitize_permission_keys(keys):
    allowed = set(PERMISSION_KEYS)
    return [key for key in keys or [] if key in allowed]


def permission_flags(keys):
    permissions = set(keys or [])
    return {
        "canManageUsers": "manage_users" in permissions,
        "canManageClients": "manage_clients" in permissions,
        "canManageCases": "manage_cases" in permissions,
        "canViewAllCases": "view_all_cases" in permissions,
        "canManageTasks": "manage_tasks" in permissions,
        "canManageDocuments": "manage_documents" in permissions,
        "canManageCalendar": "manage_calendar" in permissions,
        "canManageMailings": "manage_mailings" in permissions,
        "canUseAi": "manage_ai" in permissions,
        "canViewPlanner": "view_planner" in permissions,
        "canViewAnalytics": "view_analytics" in permissions,
        "canSeeFinance": "view_finance" in permissions,
        "canManageFinance": "manage_finance" in permissions,
        "canUseOsint": "view_osint" in permissions,
    }


def role_for_user(user):
    profile = profile_for_user(user) if user else None
    return profile.role if profile else ""


def user_can_see_all_cases(user):
    # Administrators, plus anyone given the "whole base" tile in their user card. It only
    # widens WHICH clients/cases are visible; what the user may do with them still comes
    # from the module permissions (manage_cases, view_finance, ...).
    return "view_all_cases" in permissions_for_user(user)


def request_permissions(request):
    return permissions_for_user(current_demo_user(request))


def request_can(request, permission):
    return permission in request_permissions(request)


def sanitize_case_payload_for_permissions(request, data):
    if request_can(request, "manage_finance"):
        return data
    sanitized = dict(data)
    for key in ("income", "paid", "debt", "totalFee", "firstPaymentDate", "nextPaymentDue", "financeComment"):
        sanitized.pop(key, None)
    return sanitized


def case_member_role(user):
    return CASE_MEMBER_ROLES.get(role_for_user(user), CaseMember.Role.OBSERVER)


def ensure_case_member(case, user, role=None, is_demo=False):
    if not case or not user:
        return None
    member, _created = CaseMember.objects.update_or_create(
        case=case,
        user=user,
        defaults={
            "role": role or case_member_role(user),
            "can_edit": True,
            "is_demo": is_demo,
        },
    )
    return member


def assigned_cases_for_user(user):
    if not user:
        return Case.objects.none()
    return Case.objects.select_related("client").filter(
        Q(responsible=user) | Q(team_members__user=user)
    ).distinct().order_by("client__full_name", "opened_at", "number")


def update_user_case_members(user, data):
    if not user or "assignedCaseIds" not in data:
        return
    profile = profile_for_user(user)
    if profile.role == "admin":
        CaseMember.objects.filter(user=user).delete()
        return
    selected_numbers = {str(number) for number in data.get("assignedCaseIds") or [] if number}
    CaseMember.objects.filter(user=user).exclude(case__number__in=selected_numbers).delete()
    member_role = CASE_MEMBER_ROLES.get(profile.role, CaseMember.Role.OBSERVER)
    for case in Case.objects.filter(number__in=selected_numbers):
        ensure_case_member(case, user, role=member_role)


def sync_case_members_from_payload(case, data, is_demo=False):
    ensure_case_member(case, case.responsible, is_demo=is_demo)
    for row in data.get("teamMembers") or data.get("members") or []:
        name = row.get("name") if isinstance(row, dict) else row
        user = user_for_name(name)
        ensure_case_member(case, user, role=case_member_role(user), is_demo=is_demo)


def assign_task_case_members(task, is_demo=False):
    ensure_case_member(task.case, task.responsible, is_demo=is_demo)
    for name in task.coexecutors or []:
        ensure_case_member(task.case, user_for_name(name), is_demo=is_demo)


def accessible_case_filter_for_user(user):
    if not user:
        return Q(pk__in=[])
    if user_can_see_all_cases(user):
        return Q()
    name = user_name(user)
    return (
        Q(responsible=user)
        | Q(team_members__user=user)
        | Q(tasks__responsible=user)
        | Q(events__responsible=user)
        | Q(documents__responsible_name=name)
    )


def accessible_case_queryset_for_user(user):
    queryset = Case.objects.all()
    if user_can_see_all_cases(user):
        return queryset
    if not user:
        return queryset.none()
    return queryset.filter(accessible_case_filter_for_user(user)).distinct()


def accessible_case_queryset(request):
    return accessible_case_queryset_for_user(current_demo_user(request))


def accessible_client_queryset_for_user(user):
    if user_can_see_all_cases(user):
        return Client.objects.all()
    if not user:
        return Client.objects.none()
    return Client.objects.filter(
        Q(responsible=user) | Q(cases__in=accessible_case_queryset_for_user(user))
    ).distinct()


def accessible_client_queryset(request):
    return accessible_client_queryset_for_user(current_demo_user(request))


def accessible_task_queryset(request):
    user = current_demo_user(request)
    if user_can_see_all_cases(user):
        return Task.objects.all()
    return Task.objects.filter(
        Q(case__in=accessible_case_queryset(request)) | Q(responsible=user)
    ).distinct()


def accessible_document_queryset(request):
    user = current_demo_user(request)
    if user_can_see_all_cases(user):
        return CaseDocument.objects.all()
    return CaseDocument.objects.filter(
        Q(case__in=accessible_case_queryset(request))
        | Q(case__isnull=True, responsible_name=user_name(user))
    ).distinct()


def accessible_event_queryset(request):
    user = current_demo_user(request)
    if user_can_see_all_cases(user):
        return CalendarEvent.objects.all()
    return CalendarEvent.objects.filter(
        Q(case__in=accessible_case_queryset(request)) | Q(responsible=user)
    ).distinct()


def require_case_access(request, case):
    if not case:
        return json_response({"error": "Forbidden", "message": "Справу не знайдено або немає доступу."}, status=403)
    if accessible_case_queryset(request).filter(pk=case.pk).exists():
        return None
    return json_response({"error": "Forbidden", "message": "Немає доступу до цієї справи."}, status=403)


def require_document_access(request, document):
    """Access to a document: case docs go by case access; standalone (no-case) docs are
    visible to the admin and to the user named as responsible."""
    if document.case_id:
        return require_case_access(request, document.case)
    user = current_demo_user(request)
    if user_can_see_all_cases(user) or (document.responsible_name and document.responsible_name == user_name(user)):
        return None
    return json_response({"error": "Forbidden", "message": "Немає доступу до цього документа."}, status=403)


def case_from_payload(data, fallback=None):
    number = data.get("caseId") or data.get("id") or data.get("number") or (fallback.number if fallback else "")
    return Case.objects.filter(number=number).first() if number else None


def require_permission(request, permission, message="Недостатньо прав для цієї дії."):
    user = current_demo_user(request)
    if permission not in permissions_for_user(user):
        return json_response({"error": "Forbidden", "message": message}, status=403)
    return None


def system_users_queryset():
    User = get_user_model()
    return User.objects.select_related("crm_profile").filter(crm_profile__is_active_member=True, is_active=True).order_by("id")


def current_demo_user(request):
    if request.user.is_authenticated:
        return request.user
    # Secured mode: no anonymous-as-admin fallback. permissions_for_user(None) is empty,
    # so every require_permission/accessible_* check denies anonymous callers.
    if getattr(settings, "CRM_REQUIRE_AUTH", False):
        return None
    User = get_user_model()
    return (
        User.objects.select_related("crm_profile").filter(crm_profile__role="admin", crm_profile__is_active_member=True, is_active=True).order_by("id").first()
        or User.objects.filter(is_active=True).order_by("id").first()
    )


def session_payload(request):
    user = current_demo_user(request)
    profile = profile_for_user(user) if user else None
    permissions = permissions_for_user(user)
    return {
        "authenticated": bool(request.user.is_authenticated),
        "requireAuth": bool(getattr(settings, "CRM_REQUIRE_AUTH", False)),
        "user": serialize_system_user(user) if user else None,
        "permissions": permission_flags(permissions),
        "mustChangePassword": bool(request.user.is_authenticated and profile and profile.password_temporary),
    }


AUDIT_TONES = {
    AuditLog.Action.CREATE: "green",
    AuditLog.Action.UPDATE: "blue",
    AuditLog.Action.DELETE: "red",
    AuditLog.Action.LOGIN: "green",
    AuditLog.Action.LOGOUT: "blue",
    AuditLog.Action.SYSTEM: "amber",
}


def request_ip_address(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",", 1)[0].strip() or None
    return request.META.get("REMOTE_ADDR") or None


def audit_entity_id(value):
    return str(value or "")[:128]


def audit_entity_label(value):
    return str(value or "")[:255]


def log_crm_action(request, action, entity_type, entity_id="", entity_label="", summary="", metadata=None, actor=None):
    user = actor or current_demo_user(request)
    AuditLog.objects.create(
        actor=user if getattr(user, "pk", None) else None,
        actor_label=user_name(user) if user else "Система",
        action=action,
        entity_type=entity_type,
        entity_id=audit_entity_id(entity_id),
        entity_label=audit_entity_label(entity_label),
        summary=str(summary or "")[:500],
        metadata=metadata or {},
        ip_address=request_ip_address(request),
        user_agent=str(request.META.get("HTTP_USER_AGENT", ""))[:255],
    )


def serialize_audit_log(item):
    return {
        "id": item.id,
        "date": datetime_value(item.created_at),
        "actor": item.actor_label,
        "action": item.action,
        "actionLabel": item.get_action_display(),
        "entityType": item.entity_type,
        "entityId": item.entity_id,
        "entityLabel": item.entity_label,
        "summary": item.summary,
        "tone": AUDIT_TONES.get(item.action, "blue"),
        "metadata": item.metadata,
    }


def recent_audit_logs(limit=30):
    return [serialize_audit_log(item) for item in AuditLog.objects.select_related("actor").all()[:limit]]


@csrf_exempt
@require_http_methods(["POST", "OPTIONS"])
def login_api(request):
    if request.method == "OPTIONS":
        return empty_response()
    data = parse_body(request)
    login_value = str(data.get("email") or data.get("username") or "").strip().lower()
    password = data.get("password") or ""
    User = get_user_model()
    user = (
        User.objects.filter(email__iexact=login_value, is_active=True).first()
        or User.objects.filter(username__iexact=login_value, is_active=True).first()
    )
    authenticated = authenticate(request, username=user.username if user else login_value, password=password)
    if not authenticated:
        return json_response({"error": "Invalid credentials", "message": "Невірний email або пароль."}, status=401)
    auth_login(request, authenticated)
    profile = profile_for_user(authenticated)
    profile.last_login_at = timezone.now()
    profile.save(update_fields=["last_login_at", "updated_at"])
    log_crm_action(
        request,
        AuditLog.Action.LOGIN,
        "user",
        authenticated.id,
        user_name(authenticated),
        f"{user_name(authenticated)} увійшов у CRM.",
        actor=authenticated,
    )
    return json_response(session_payload(request))


@csrf_exempt
@require_http_methods(["POST", "OPTIONS"])
def logout_api(request):
    if request.method == "OPTIONS":
        return empty_response()
    if request.user.is_authenticated:
        log_crm_action(
            request,
            AuditLog.Action.LOGOUT,
            "user",
            request.user.id,
            user_name(request.user),
            f"{user_name(request.user)} вийшов із CRM.",
            actor=request.user,
        )
    auth_logout(request)
    return json_response(session_payload(request))


@require_http_methods(["POST", "OPTIONS"])
def change_password_api(request):
    if request.method == "OPTIONS":
        return empty_response()
    if not request.user.is_authenticated:
        return json_response({"error": "Unauthorized", "message": "Потрібно увійти в систему."}, status=401)
    data = parse_body(request)
    password = str(data.get("password") or "").strip()
    if len(password) < 8:
        return json_response({"error": "Invalid password", "message": "Пароль має містити щонайменше 8 символів."}, status=400)
    request.user.set_password(password)
    request.user.save(update_fields=["password"])
    profile = profile_for_user(request.user)
    now = timezone.now()
    profile.password_temporary = False
    profile.password_updated_at = now
    profile.last_login_at = now
    profile.save(update_fields=["password_temporary", "password_updated_at", "last_login_at", "updated_at"])
    update_session_auth_hash(request, request.user)
    log_crm_action(
        request,
        AuditLog.Action.UPDATE,
        "user",
        request.user.id,
        user_name(request.user),
        f"{user_name(request.user)} змінив пароль доступу.",
        actor=request.user,
    )
    return json_response(session_payload(request))


@require_http_methods(["PUT", "PATCH", "OPTIONS"])
def profile_api(request):
    """Self-service: any logged-in user updates their OWN name, email, phone and photo.

    Deliberately does NOT touch role/access/permissions — those stay admin-only.
    """
    if request.method == "OPTIONS":
        return empty_response()
    user = current_demo_user(request)
    if user is None:
        return json_response({"error": "Unauthorized", "message": "Потрібно увійти в систему."}, status=401)
    data = parse_body(request)
    profile = profile_for_user(user)
    name = str(data.get("name") or user_name(user) or "").strip()
    email = str(data.get("email") or user.email or "").strip().lower()
    user.first_name = name
    user.email = email
    user.save(update_fields=["first_name", "email"])
    if "photo" in data:
        profile.photo_label = str(data.get("photo") or "").strip() or initials_from_name(name)
    if "phone" in data:
        profile.phone = str(data.get("phone") or "").strip()
    profile.save()
    log_crm_action(
        request,
        AuditLog.Action.UPDATE,
        "user",
        user.id,
        user_name(user),
        f"{user_name(user)} оновив свій профіль.",
        actor=user,
    )
    return json_response(session_payload(request))


@require_http_methods(["GET", "POST", "OPTIONS"])
def users_api(request):
    if request.method == "OPTIONS":
        return empty_response()
    if request.method == "POST":
        forbidden = require_permission(request, "manage_users", "Користувачами може керувати тільки адміністратор.")
        if forbidden:
            return forbidden
        user = upsert_system_user(parse_body(request))
        log_crm_action(request, AuditLog.Action.CREATE, "user", user.id, user_name(user), f"Додано користувача {user_name(user)}.")
        return json_response(serialize_system_user(user))
    forbidden = require_permission(request, "manage_users", "Перегляд списку користувачів доступний лише адміністратору.")
    if forbidden:
        return forbidden
    return json_response({"results": [serialize_system_user(user) for user in system_users_queryset()]})


@require_http_methods(["GET", "PUT", "PATCH", "DELETE", "OPTIONS"])
def user_detail_api(request, user_id):
    if request.method == "OPTIONS":
        return empty_response()
    try:
        user = get_user_model().objects.select_related("crm_profile").get(pk=user_id)
    except get_user_model().DoesNotExist as exc:
        raise Http404("User not found") from exc
    if request.method == "GET":
        viewer = current_demo_user(request)
        if not (viewer and viewer.id == user.id) and "manage_users" not in permissions_for_user(viewer):
            return json_response({"error": "Forbidden", "message": "Недостатньо прав для перегляду користувача."}, status=403)
        return json_response(serialize_system_user(user))
    if request.method == "DELETE":
        forbidden = require_permission(request, "manage_users", "Користувачами може керувати тільки адміністратор.")
        if forbidden:
            return forbidden
        profile = profile_for_user(user)
        profile.is_active_member = False
        profile.save(update_fields=["is_active_member", "updated_at"])
        user.is_active = False
        user.save(update_fields=["is_active"])
        log_crm_action(request, AuditLog.Action.DELETE, "user", user.id, user_name(user), f"Видалено користувача {user_name(user)}.")
        return json_response({"deleted": user_id})
    forbidden = require_permission(request, "manage_users", "Користувачами може керувати тільки адміністратор.")
    if forbidden:
        return forbidden
    updated = upsert_system_user(parse_body(request), user)
    log_crm_action(request, AuditLog.Action.UPDATE, "user", updated.id, user_name(updated), f"Оновлено доступ користувача {user_name(updated)}.")
    return json_response(serialize_system_user(updated))


@require_GET
def session_api(request):
    return json_response(session_payload(request))


@require_http_methods(["GET", "POST", "OPTIONS"])
def clients_api(request):
    if request.method == "OPTIONS":
        return empty_response()
    if request.method == "POST":
        forbidden = require_permission(request, "manage_clients", "Клієнтами можуть керувати адміністратор або адвокат.")
        if forbidden:
            return forbidden
        client = upsert_client(parse_body(request))
        log_crm_action(request, AuditLog.Action.CREATE, "client", client.id, client.full_name, f"Створено клієнта {client.full_name}.")
        return json_response(serialize_client(client))
    items = accessible_client_queryset(request).prefetch_related("communications", "cases").order_by("full_name")
    return json_response({"results": [serialize_client(item) for item in items]})


@require_http_methods(["GET", "PUT", "PATCH", "DELETE", "OPTIONS"])
def client_detail_api(request, client_id):
    if request.method == "OPTIONS":
        return empty_response()
    try:
        client = Client.objects.get(pk=client_id)
    except Client.DoesNotExist as exc:
        raise Http404("Client not found") from exc
    if not accessible_client_queryset(request).filter(pk=client.pk).exists():
        return json_response({"error": "Forbidden", "message": "Немає доступу до цього клієнта."}, status=403)
    if request.method == "GET":
        return json_response(serialize_client(client))
    if request.method == "DELETE":
        forbidden = require_permission(request, "manage_clients", "Клієнтами можуть керувати адміністратор або адвокат.")
        if forbidden:
            return forbidden
        client_name = client.full_name
        case_ids = list(client.cases.values_list("id", flat=True))
        with transaction.atomic():
            Payment.objects.filter(Q(client=client) | Q(case_id__in=case_ids)).delete()
            Invoice.objects.filter(Q(client=client) | Q(case_id__in=case_ids)).delete()
            Expense.objects.filter(Q(client=client) | Q(case_id__in=case_ids)).delete()
            Task.objects.filter(Q(client=client) | Q(case_id__in=case_ids)).delete()
            CalendarEvent.objects.filter(Q(client=client) | Q(case_id__in=case_ids)).delete()
            ClientCommunication.objects.filter(Q(client=client) | Q(case_id__in=case_ids)).delete()
            Case.objects.filter(id__in=case_ids).delete()
            client.delete()
        log_crm_action(request, AuditLog.Action.DELETE, "client", client_id, client_name, f"Видалено клієнта {client_name}.")
        return json_response({"deleted": client_id})
    forbidden = require_permission(request, "manage_clients", "Клієнтами можуть керувати адміністратор або адвокат.")
    if forbidden:
        return forbidden
    updated = upsert_client(parse_body(request), client)
    log_crm_action(request, AuditLog.Action.UPDATE, "client", updated.id, updated.full_name, f"Оновлено клієнта {updated.full_name}.")
    return json_response(serialize_client(updated))


@require_http_methods(["GET", "POST", "OPTIONS"])
def client_communications_api(request, client_id):
    if request.method == "OPTIONS":
        return empty_response()
    try:
        client = Client.objects.get(pk=client_id)
    except Client.DoesNotExist as exc:
        raise Http404("Client not found") from exc
    if not accessible_client_queryset(request).filter(pk=client.pk).exists():
        return json_response({"error": "Forbidden", "message": "Немає доступу до цього клієнта."}, status=403)
    if request.method == "POST":
        forbidden = require_permission(request, "manage_clients", "Комунікації клієнта можуть змінювати адміністратор або адвокат.")
        if forbidden:
            return forbidden
        item = upsert_client_communication({**parse_body(request), "clientId": client.id}, client=client)
        log_crm_action(request, AuditLog.Action.CREATE, "client_communication", item.id, item.title, f"Додано комунікацію з клієнтом {client.full_name}: {item.title}.")
        return json_response(serialize_client_communication(item))
    items = client.communications.select_related("author", "case").order_by("-date", "-id")
    return json_response({"results": [serialize_client_communication(item) for item in items]})


@require_http_methods(["GET", "PUT", "PATCH", "DELETE", "OPTIONS"])
def client_communication_detail_api(request, communication_id):
    if request.method == "OPTIONS":
        return empty_response()
    try:
        item = ClientCommunication.objects.select_related("client", "author", "case").get(pk=communication_id)
    except ClientCommunication.DoesNotExist as exc:
        raise Http404("Client communication not found") from exc
    if item.client_id and not accessible_client_queryset(request).filter(pk=item.client_id).exists():
        return json_response({"error": "Forbidden", "message": "Немає доступу до цієї комунікації."}, status=403)
    if request.method == "GET":
        return json_response(serialize_client_communication(item))
    if request.method == "DELETE":
        forbidden = require_permission(request, "manage_clients", "Комунікації клієнта можуть змінювати адміністратор або адвокат.")
        if forbidden:
            return forbidden
        log_crm_action(request, AuditLog.Action.DELETE, "client_communication", item.id, item.title, f"Видалено комунікацію з клієнтом {item.client.full_name}: {item.title}.")
        item.delete()
        return json_response({"deleted": communication_id})
    forbidden = require_permission(request, "manage_clients", "Комунікації клієнта можуть змінювати адміністратор або адвокат.")
    if forbidden:
        return forbidden
    updated = upsert_client_communication(parse_body(request), item)
    log_crm_action(request, AuditLog.Action.UPDATE, "client_communication", updated.id, updated.title, f"Оновлено комунікацію з клієнтом {updated.client.full_name}: {updated.title}.")
    return json_response(serialize_client_communication(updated))


@require_http_methods(["GET", "POST", "OPTIONS"])
def cases_api(request):
    if request.method == "OPTIONS":
        return empty_response()
    include_finance = request_can(request, "view_finance")
    if request.method == "POST":
        forbidden = require_permission(request, "manage_cases", "Справами можуть керувати адміністратор або адвокат.")
        if forbidden:
            return forbidden
        data = sanitize_case_payload_for_permissions(request, parse_body(request))
        current_user = current_demo_user(request)
        if role_for_user(current_user) != "admin" and not data.get("responsible"):
            data["responsible"] = user_name(current_user)
        try:
            item = upsert_case(data)
        except CaseNumberInUse as exc:
            return json_response({"error": "number_taken", "message": f"Справа з номером «{exc.number}» вже існує. Вкажіть інший номер."}, status=400)
        ensure_case_member(item, current_user)
        log_crm_action(request, AuditLog.Action.CREATE, "case", item.number, item.title, f"Створено справу №{item.number}: {item.title}.")
        return json_response(serialize_case(item, include_finance=include_finance))
    items = accessible_case_queryset(request).select_related("client", "responsible").prefetch_related("documents", "tasks", "events", "team_members").order_by("client__full_name", "opened_at")
    return json_response({"results": [serialize_case(item, include_finance=include_finance) for item in items]})


@require_http_methods(["GET", "PUT", "PATCH", "DELETE", "OPTIONS"])
def case_detail_api(request, case_number):
    if request.method == "OPTIONS":
        return empty_response()
    try:
        item = Case.objects.get(number=case_number)
    except Case.DoesNotExist as exc:
        raise Http404("Case not found") from exc
    include_finance = request_can(request, "view_finance")
    forbidden = require_case_access(request, item)
    if forbidden:
        return forbidden
    if request.method == "GET":
        return json_response(serialize_case(item, include_finance=include_finance))
    if request.method == "DELETE":
        forbidden = require_permission(request, "manage_cases", "Справами можуть керувати адміністратор або адвокат.")
        if forbidden:
            return forbidden
        with transaction.atomic():
            Task.objects.filter(case=item).delete()
            CalendarEvent.objects.filter(case=item).delete()
            # Invoice.case / Payment.case are PROTECT — remove them explicitly,
            # otherwise item.delete() raises ProtectedError (500). Expense is SET_NULL
            # but we drop it too so no orphaned finance tail survives the case.
            Payment.objects.filter(case=item).delete()
            Invoice.objects.filter(case=item).delete()
            Expense.objects.filter(case=item).delete()
            log_crm_action(request, AuditLog.Action.DELETE, "case", item.number, item.title, f"Видалено справу №{item.number}: {item.title}.")
            item.delete()
        return json_response({"deleted": case_number})
    forbidden = require_permission(request, "manage_cases", "Справами можуть керувати адміністратор або адвокат.")
    if forbidden:
        return forbidden
    data = sanitize_case_payload_for_permissions(request, parse_body(request))
    try:
        updated = upsert_case(data, item)
    except CaseNumberInUse as exc:
        return json_response({"error": "number_taken", "message": f"Справа з номером «{exc.number}» вже існує. Вкажіть інший номер."}, status=400)
    log_crm_action(request, AuditLog.Action.UPDATE, "case", updated.number, updated.title, f"Оновлено справу №{updated.number}: {updated.title}.")
    return json_response(serialize_case(updated, include_finance=include_finance))


@require_http_methods(["GET", "POST", "OPTIONS"])
def ai_assistants_api(request):
    """List (GET) connected case numbers, or connect a case (POST {caseNumber})."""
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_ai", "AI помічники доступні адміністратору та адвокату.")
    if forbidden:
        return forbidden
    if request.method == "GET":
        items = [
            {"caseNumber": a.case_number, "active": a.active}
            for a in AiCaseAssistant.objects.all()
        ]
        return json_response({"results": items})

    data = parse_body(request)
    case_number = str(data.get("caseNumber") or "").strip()[:64]
    if not case_number:
        return json_response({"error": "bad", "message": "Не вказано справу."}, status=400)
    if not Case.objects.filter(number=case_number).exists():
        return json_response({"error": "not_found", "message": "Справу не знайдено."}, status=404)
    AiCaseAssistant.objects.get_or_create(case_number=case_number)
    return json_response({"connected": case_number, "active": True})


@require_http_methods(["PATCH", "DELETE", "OPTIONS"])
def ai_assistant_detail_api(request, case_number):
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_ai", "AI помічники доступні адміністратору та адвокату.")
    if forbidden:
        return forbidden
    case_number = str(case_number or "").strip()[:64]
    if request.method == "PATCH":
        data = parse_body(request)
        assistant, _ = AiCaseAssistant.objects.get_or_create(case_number=case_number)
        assistant.active = bool(data.get("active"))
        assistant.save(update_fields=["active"])
        return json_response({"caseNumber": case_number, "active": assistant.active})
    AiCaseAssistant.objects.filter(case_number=case_number).delete()
    return json_response({"disconnected": case_number})


# Anthropic prices, USD per 1M tokens (input, output, cache-read, cache-write).
AI_MODEL_PRICING = {
    "claude-opus-4-8": (5.0, 25.0, 0.5, 6.25),
    "claude-opus-4-7": (5.0, 25.0, 0.5, 6.25),
    "claude-sonnet-5": (3.0, 15.0, 0.3, 3.75),
    "claude-haiku-4-5": (1.0, 5.0, 0.1, 1.25),
}


@require_http_methods(["GET", "OPTIONS"])
def ai_usage_api(request):
    """Token usage + estimated spend/remaining for the AI помічники."""
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_ai", "Статистика AI доступна адміністратору та адвокату.")
    if forbidden:
        return forbidden
    usage, _ = AiUsage.objects.get_or_create(key="global")
    ai_config = (crm_settings_instance().integration_settings or {}).get("AI", {})
    model = str(ai_config.get("model") or "claude-opus-4-8").strip()
    price_in, price_out, price_cr, price_cw = AI_MODEL_PRICING.get(model, AI_MODEL_PRICING["claude-opus-4-8"])
    cost = (
        usage.input_tokens * price_in
        + usage.output_tokens * price_out
        + usage.cache_read_tokens * price_cr
        + usage.cache_write_tokens * price_cw
    ) / 1_000_000.0

    try:
        budget = float(str(ai_config.get("budgetUsd") or "").replace(",", ".") or 0)
    except ValueError:
        budget = 0.0
    remaining = max(budget - cost, 0.0) if budget > 0 else None
    # Average cost per request (fallback to a typical estimate before any requests).
    avg_cost = (cost / usage.request_count) if usage.request_count else 0.06
    requests_left = int(remaining / avg_cost) if (remaining is not None and avg_cost > 0) else None

    return json_response({
        "requestCount": usage.request_count,
        "inputTokens": usage.input_tokens,
        "outputTokens": usage.output_tokens,
        "cacheReadTokens": usage.cache_read_tokens,
        "cacheWriteTokens": usage.cache_write_tokens,
        "model": model,
        "estimatedCostUsd": round(cost, 4),
        "budgetUsd": round(budget, 2) if budget > 0 else None,
        "remainingUsd": round(remaining, 4) if remaining is not None else None,
        "estimatedRequestsLeft": requests_left,
        "avgCostUsd": round(avg_cost, 4),
    })


def build_ai_system_prompt(case, helper_label, skill_content=None, knowledge_docs=None):
    """Assemble the system prompt for the AI помічник from real case data.

    The model must reason only from the material we pass here — no invented facts.
    `skill_content` is the bureau's editable per-area expertise (see AiSkill).
    """
    lines = [
        "Ти — AI-помічник української адвокатської CRM. Відповідай українською мовою, "
        "стисло і по суті, з практичними висновками для адвоката.",
        "Ти допомагаєш аналізувати справу, перевіряти строки та ризики, готувати план дій "
        "і процесуальні документи на основі наданих матеріалів.",
        "Не вигадуй фактів, дат чи норм, яких немає в матеріалах справи.",
        # Document mode — the lawyer wants a FINISHED document, not "AI text".
        "ВАЖЛИВО. Коли користувач просить СКЛАСТИ / ПІДГОТУВАТИ / НАПИСАТИ документ "
        "(клопотання, заяву, позовну заяву, скаргу, адвокатський запит, договір, відзив тощо) — "
        "поверни ГОТОВИЙ, ОФОРМЛЕНИЙ документ у фінальному вигляді, придатний до друку/подачі. "
        "СУВОРО ЗАБОРОНЕНО: вступні фрази й коментарі («ось», «нижче», «тримайте»), позначки "
        "«Чернетка»/«Draft», markdown-символи (##, **, ---, > ), а також пояснення чи "
        "попередження ВСЕРЕДИНІ тексту документа. "
        "Дотримуйся структури документа: адресат (кому) → назва документа великими літерами по "
        "центру → вступна частина (хто звертається) → мотивувальна частина (обставини, посилання "
        "на норми) → прохальна частина («ПРОШУ:») → додатки → дата і підпис. "
        "Заповнюй усі відомі дані зі справи. Для невідомих даних став ЧИСТИЙ пропуск "
        "«____________» — НЕ пиши інструкції в дужках на кшталт «_(зазначити ПІБ слідчого)_». "
        "Якщо для документа бракує важливих даних — НЕ став попередження вгорі чи всередині; "
        "натомість ПІСЛЯ всього документа, з нового рядка після роздільника «— — —», додай "
        "короткий блок «Що уточнити перед подачею:» простим списком (цей блок — не частина "
        "документа, його адвокат використає як чек-лист).",
        "Для звичайних питань (не документів) відповідай як консультант: стисло, по суті; "
        "якщо даних бракує для відповіді — прямо скажи, чого саме.",
    ]
    if helper_label:
        lines.append(f"Профіль помічника: {helper_label}.")
    if skill_content and skill_content.strip():
        lines.append(
            "\n== Спеціалізація та настанови бюро (дотримуйся їх) ==\n"
            + skill_content.strip()
        )
    if knowledge_docs:
        budget = 30000  # cap injected knowledge (~8k tokens) to control cost/context
        chunks = []
        for doc in knowledge_docs:
            text = (doc.content or "").strip()
            if not text:
                continue
            remaining = budget - sum(len(c) for c in chunks)
            if remaining <= 0:
                break
            snippet = text[:remaining]
            chunks.append(f"### Файл: {doc.filename}\n{snippet}")
        if chunks:
            lines.append(
                "\n== База знань бюро (шаблони, методички, матеріали) ==\n"
                "Використовуй ці матеріали як зразки та джерело позиції бюро:\n\n"
                + "\n\n".join(chunks)
            )
    if case is None:
        lines.append("\nЗагальна консультація без прив'язки до конкретної справи.")
        return "\n".join(lines)

    lines.append("\n== Матеріали справи ==")
    lines.append(f"Номер: {case.number}")
    lines.append(f"Назва: {case.title}")
    lines.append(f"Тип: {case.practice_area or '—'}")
    lines.append(f"Статус: {case.status or '—'}")
    if case.stage:
        lines.append(f"Етап: {case.stage}")
    if case.client_id:
        lines.append(f"Клієнт: {case.client.full_name}")
    if case.description:
        lines.append(f"Опис: {case.description}")
    parties = [p for p in (case.parties or []) if isinstance(p, dict)]
    if parties:
        lines.append("Сторони: " + "; ".join(
            f"{p.get('name', '').strip()} ({p.get('status', '').strip()})".strip()
            for p in parties if p.get("name")
        ))
    actions = [a for a in (case.procedural_actions or []) if isinstance(a, dict)]
    if actions:
        lines.append("Процесуальні дії: " + "; ".join(
            str(a.get("name") or a.get("title") or "").strip() for a in actions if (a.get("name") or a.get("title"))
        )[:1500])
    docs = list(case.documents.all()[:20])
    if docs:
        lines.append("Документи: " + "; ".join(f"{d.title} [{d.status}]" for d in docs))
        # Full text of each document so the помічник reasons from actual content,
        # not just titles. Capped to keep input cost/context under control.
        doc_budget = 40000
        used = 0
        doc_chunks = []
        for d in docs:
            if used >= doc_budget:
                doc_chunks.append("### …\n[Решту документів пропущено: перевищено ліміт обсягу.]")
                break
            text = case_document_text(d)
            if not text:
                continue
            snippet = text[: doc_budget - used]
            used += len(snippet)
            cut = " …(текст обрізано)" if len(text) > len(snippet) else ""
            doc_chunks.append(f"### {d.title} [{d.status}]\n{snippet}{cut}")
        if doc_chunks:
            lines.append(
                "\n== Повний зміст документів справи ==\n"
                "Аналізуй справу за фактичним змістом цих документів (а не лише за назвами):\n\n"
                + "\n\n".join(doc_chunks)
            )
    history = [h for h in (case.history or []) if isinstance(h, dict)][:12]
    if history:
        lines.append("Історія: " + "; ".join(
            f"{h.get('date', '')} {h.get('text', '')}".strip() for h in history if h.get("text")
        )[:1500])
    return "\n".join(lines)


def ai_attachment_blocks_from_bytes(name, raw):
    """Core: build model attachment blocks/text from raw bytes. Returns (blocks, text, error).

    - зображення (png/jpg/gif/webp) → image-блок (Claude «бачить» скани/фото напряму, без OCR);
    - pdf → document-блок (нативне читання, зокрема сканованих);
    - docx/txt/md → витягнутий текст (додається до повідомлення).
    """
    name = (name or "").lower()
    if len(raw) > 12 * 1024 * 1024:
        return [], "", "Файл завеликий (макс. 12 МБ)."
    image_types = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}
    for ext, media_type in image_types.items():
        if name.endswith(ext):
            data = base64.b64encode(raw).decode("ascii")
            return ([{"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}], "", None)
    if name.endswith(".pdf"):
        data = base64.b64encode(raw).decode("ascii")
        return ([{"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": data}}], "", None)
    if name.endswith((".docx", ".txt", ".md", ".markdown", ".text")):
        text, error = extract_text_from_bytes(name, raw)
        if error:
            return [], "", error
        if not (text or "").strip():
            return [], "", "У файлі не знайдено тексту."
        return ([], text[:40000], None)
    return [], "", "Формат не підтримується. Дозволені: зображення (png/jpg), pdf, docx, txt."


def ai_attachment_blocks(uploaded):
    """Attachment blocks from an uploaded chat file (see ai_attachment_blocks_from_bytes)."""
    return ai_attachment_blocks_from_bytes(uploaded.name, uploaded.read())


def ai_attachment_blocks_from_document(doc):
    """Attachment blocks from an existing CaseDocument (Документообіг). Prefers the stored
    file (image/pdf/docx); falls back to its in-app text (content field)."""
    file = getattr(doc, "file", None)
    if file and getattr(file, "name", ""):
        try:
            file.open("rb")
            raw = file.read()
        except Exception:
            raw = None
        finally:
            try:
                file.close()
            except Exception:
                pass
        if raw:
            return ai_attachment_blocks_from_bytes(file.name, raw)
    content = case_document_text(doc)
    if (content or "").strip():
        return [], content[:40000], None
    return [], "", "У документі немає тексту для аналізу (можливо, це зовнішнє посилання або порожній файл)."


def ai_budget_status(ai_config=None):
    """(exceeded, message) — hard-stop коли витрачено налаштований бюджет AI (USD)."""
    if ai_config is None:
        ai_config = (crm_settings_instance().integration_settings or {}).get("AI", {})
    try:
        budget = float(str(ai_config.get("budgetUsd") or "").replace(",", ".") or 0)
    except ValueError:
        budget = 0.0
    if budget <= 0:
        return False, ""
    usage, _ = AiUsage.objects.get_or_create(key="global")
    model = str(ai_config.get("model") or "claude-opus-4-8").strip()
    price_in, price_out, price_cr, price_cw = AI_MODEL_PRICING.get(model, AI_MODEL_PRICING["claude-opus-4-8"])
    cost = (usage.input_tokens * price_in + usage.output_tokens * price_out
            + usage.cache_read_tokens * price_cr + usage.cache_write_tokens * price_cw) / 1_000_000.0
    if cost >= budget:
        return True, f"Досягнуто ліміт бюджету AI (${budget:.2f}). Збільште ліміт у Налаштування → AI, щоб продовжити."
    return False, ""


def _record_ai_usage(usage, helper_key, request, case):
    """Shared usage accounting for chat / chat-stream (skill counter + tokens + audit)."""
    if helper_key:
        skill_row, _ = AiSkill.objects.get_or_create(area_key=helper_key)
        AiSkill.objects.filter(pk=skill_row.pk).update(request_count=F("request_count") + 1)
    if usage is not None:
        AiUsage.objects.get_or_create(key="global")
        AiUsage.objects.filter(key="global").update(
            request_count=F("request_count") + 1,
            input_tokens=F("input_tokens") + (getattr(usage, "input_tokens", 0) or 0),
            output_tokens=F("output_tokens") + (getattr(usage, "output_tokens", 0) or 0),
            cache_read_tokens=F("cache_read_tokens") + (getattr(usage, "cache_read_input_tokens", 0) or 0),
            cache_write_tokens=F("cache_write_tokens") + (getattr(usage, "cache_creation_input_tokens", 0) or 0),
        )
    if case is not None:
        log_crm_action(request, AuditLog.Action.UPDATE, "case", case.number, case.title, f"AI-помічник відповів у справі №{case.number}.")


def _prepare_ai_chat(request):
    """Shared setup for chat + chat-stream: parse input (JSON or multipart), budget guard,
    load case, build messages (+ attachment) and system prompt. Returns (ctx, None) or
    (None, error_response)."""
    attachment = None
    if request.content_type and request.content_type.startswith("multipart/"):
        post = request.POST
        data = {key: post.get(key, "") for key in ("message", "caseNumber", "helper", "helperKey")}
        try:
            data["history"] = json.loads(post.get("history") or "[]")
        except (ValueError, TypeError):
            data["history"] = []
        attachment = request.FILES.get("attachment")
    else:
        data = parse_body(request)
    message = str(data.get("message") or "").strip()
    if not message and not attachment and not data.get("attachmentDocumentId"):
        return None, json_response({"error": "empty", "message": "Порожній запит."}, status=400)
    try:
        import anthropic  # noqa: F401
    except ImportError:
        return None, json_response({"error": "no_sdk", "message": "AI-бібліотека не встановлена на сервері (pip install anthropic)."}, status=503)
    ai_config = (crm_settings_instance().integration_settings or {}).get("AI", {})
    api_key = str(ai_config.get("apiKey") or "").strip() or getattr(settings, "ANTHROPIC_API_KEY", "") or os.environ.get("ANTHROPIC_API_KEY", "")
    ai_model = str(ai_config.get("model") or "").strip() or getattr(settings, "ANTHROPIC_MODEL", "claude-opus-4-8")
    if not api_key:
        return None, json_response({"error": "no_key", "message": "AI не налаштований: додайте ключ Anthropic у Налаштування → AI (або ANTHROPIC_API_KEY на сервері)."}, status=503)
    exceeded, budget_msg = ai_budget_status(ai_config)
    if exceeded:
        return None, json_response({"error": "budget", "message": budget_msg}, status=402)
    case = None
    case_number = str(data.get("caseNumber") or "").strip()
    if case_number:
        case = Case.objects.filter(number=case_number).select_related("client").prefetch_related("documents").first()
        if case:
            forbidden = require_case_access(request, case)
            if forbidden:
                return None, forbidden
    messages = []
    for turn in (data.get("history") or [])[-20:]:
        if not isinstance(turn, dict):
            continue
        role = turn.get("role")
        text = str(turn.get("text") or "").strip()
        if role in ("user", "assistant") and text:
            messages.append({"role": role, "content": text})
    attach_blocks, attach_text, attach_name = [], "", ""
    if attachment is not None:
        attach_blocks, attach_text, attach_error = ai_attachment_blocks(attachment)
        attach_name = attachment.name
        if attach_error:
            return None, json_response({"error": "attach", "message": attach_error}, status=400)
    elif data.get("attachmentDocumentId"):
        doc = CaseDocument.objects.filter(pk=data.get("attachmentDocumentId")).select_related("case", "case__client").first()
        if not doc:
            return None, json_response({"error": "attach", "message": "Документ не знайдено."}, status=404)
        forbidden = require_document_access(request, doc)
        if forbidden:
            return None, forbidden
        attach_blocks, attach_text, attach_error = ai_attachment_blocks_from_document(doc)
        attach_name = doc.title
        if attach_error:
            return None, json_response({"error": "attach", "message": attach_error}, status=400)
    user_text = message
    if attach_text:
        user_text = (f"{message}\n\n" if message else "") + f"=== Прикріплений документ «{attach_name}» ===\n{attach_text}"
    if attach_blocks:
        blocks = list(attach_blocks)
        blocks.append({"type": "text", "text": user_text or f"Проаналізуй прикріплений документ «{attach_name}»."})
        messages.append({"role": "user", "content": blocks})
    else:
        messages.append({"role": "user", "content": user_text})
    while messages and messages[0]["role"] != "user":
        messages.pop(0)
    skill_content = ""
    knowledge_docs = []
    helper_key = str(data.get("helperKey") or "").strip()
    if helper_key:
        skill = AiSkill.objects.filter(area_key=helper_key).first()
        if skill:
            skill_content = skill.content
        knowledge_docs = list(AiKnowledgeDoc.objects.filter(area_key=helper_key))
    system_prompt = build_ai_system_prompt(case, data.get("helper"), skill_content, knowledge_docs)
    return {"api_key": api_key, "model": ai_model, "messages": messages,
            "system_prompt": system_prompt, "case": case, "helper_key": helper_key}, None


@require_http_methods(["POST", "OPTIONS"])
def ai_chat_api(request):
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_ai", "AI-помічник доступний адміністратору та адвокату.")
    if forbidden:
        return forbidden
    ctx, err = _prepare_ai_chat(request)
    if err:
        return err
    import anthropic
    client = anthropic.Anthropic(api_key=ctx["api_key"])
    try:
        response = client.messages.create(
            model=ctx["model"], max_tokens=6000, system=ctx["system_prompt"],
            thinking={"type": "adaptive"}, output_config={"effort": "medium"}, messages=ctx["messages"],
        )
    except anthropic.AuthenticationError:
        return json_response({"error": "auth", "message": "AI-ключ Anthropic недійсний. Перевірте ключ у Налаштування → AI."}, status=503)
    except anthropic.RateLimitError:
        return json_response({"error": "rate_limit", "message": "Забагато запитів до AI за короткий час. Зачекайте кілька секунд і повторіть."}, status=429)
    except anthropic.APIStatusError as exc:
        text = str(getattr(exc, "message", "") or exc).lower()
        if any(w in text for w in ("credit balance", "billing", "quota", "insufficient")):
            return json_response({"error": "no_credits", "message": "Закінчилися кредити Anthropic. Поповніть рахунок на console.anthropic.com — і помічник одразу знову працюватиме."}, status=402)
        return json_response({"error": "api", "message": f"AI-сервіс повернув помилку ({exc.status_code}). Спробуйте пізніше."}, status=502)
    except Exception:
        return json_response({"error": "api", "message": "Не вдалося звернутися до AI-сервісу. Спробуйте пізніше."}, status=502)
    reply = "".join(getattr(block, "text", "") for block in response.content if getattr(block, "type", "") == "text").strip()
    if not reply:
        reply = "AI не повернув відповіді. Спробуйте переформулювати запит."
    _record_ai_usage(getattr(response, "usage", None), ctx["helper_key"], request, ctx["case"])
    return json_response({"reply": reply})


@require_http_methods(["POST", "OPTIONS"])
def ai_chat_stream_api(request):
    """Streaming версія ai_chat_api — віддає відповідь текстом по частинах (text/plain). На
    помилці під час стріму шле маркер `[[AI_ERROR]] …`; фронт відкочується на нестрімовий
    ендпоінт, якщо стрім недоступний (напр., буферизуючий проксі)."""
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_ai", "AI-помічник доступний адміністратору та адвокату.")
    if forbidden:
        return forbidden
    ctx, err = _prepare_ai_chat(request)
    if err:
        return err
    import anthropic

    def generate():
        client = anthropic.Anthropic(api_key=ctx["api_key"])
        final_usage = None
        try:
            with client.messages.stream(
                model=ctx["model"], max_tokens=6000, system=ctx["system_prompt"],
                thinking={"type": "adaptive"}, output_config={"effort": "medium"}, messages=ctx["messages"],
            ) as stream:
                for text in stream.text_stream:
                    if text:
                        yield text
                final_usage = getattr(stream.get_final_message(), "usage", None)
        except anthropic.AuthenticationError:
            yield "[[AI_ERROR]] AI-ключ Anthropic недійсний."
            return
        except anthropic.RateLimitError:
            yield "[[AI_ERROR]] Забагато запитів до AI. Зачекайте кілька секунд і повторіть."
            return
        except anthropic.APIStatusError as exc:
            low = str(getattr(exc, "message", "") or exc).lower()
            if any(w in low for w in ("credit balance", "billing", "quota", "insufficient")):
                yield "[[AI_ERROR]] Закінчилися кредити Anthropic."
            else:
                yield f"[[AI_ERROR]] AI-сервіс повернув помилку ({exc.status_code})."
            return
        except Exception:
            yield "[[AI_ERROR]] Не вдалося звернутися до AI-сервісу."
            return
        _record_ai_usage(final_usage, ctx["helper_key"], request, ctx["case"])

    response = StreamingHttpResponse(generate(), content_type="text/plain; charset=utf-8")
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response


def _parse_ai_review_json(raw):
    """Parse the model's JSON document review; tolerate code fences / stray text.

    Falls back to a single 'about' block with the raw text if JSON can't be
    recovered, so the UI always has something to show.
    """
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    data = None
    try:
        data = json.loads(text)
    except Exception:
        match = re.search(r"\{.*\}", text, re.S)
        if match:
            try:
                data = json.loads(match.group(0))
            except Exception:
                data = None
    if not isinstance(data, dict):
        return {"about": text[:1500] or "AI не повернув структуровану відповідь.", "findings": [], "conclusion": ""}
    findings = []
    for item in (data.get("findings") or []):
        if not isinstance(item, dict):
            continue
        severity = str(item.get("severity") or "medium").lower()
        if severity not in ("high", "medium", "low"):
            severity = "medium"
        findings.append({
            "severity": severity,
            "title": str(item.get("title") or "").strip()[:200],
            "detail": str(item.get("detail") or "").strip()[:1200],
            "fix": str(item.get("fix") or "").strip()[:1200],
        })
    return {
        "about": str(data.get("about") or "").strip()[:1500],
        "findings": findings,
        "conclusion": str(data.get("conclusion") or "").strip()[:1200],
    }


@require_http_methods(["POST", "OPTIONS"])
def ai_document_review_api(request, document_id):
    """AI-перевірка одного документа: читає його повний текст і повертає
    структуровані зауваження (about / findings[severity,title,detail,fix] / conclusion)."""
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_ai", "AI-перевірка доступна адміністратору та адвокату.")
    if forbidden:
        return forbidden
    item = CaseDocument.objects.filter(pk=document_id).select_related("case", "case__client").first()
    if not item:
        return json_response({"error": "not_found", "message": "Документ не знайдено."}, status=404)
    forbidden = require_document_access(request, item)
    if forbidden:
        return forbidden

    doc_text = case_document_text(item)
    if len((doc_text or "").strip()) < 30:
        return json_response(
            {"error": "no_text", "message": "У документі немає тексту для аналізу (можливо, це зовнішнє посилання або скан без текстового шару)."},
            status=400,
        )

    try:
        import anthropic
    except ImportError:
        return json_response({"error": "no_sdk", "message": "AI-бібліотека не встановлена на сервері."}, status=503)

    ai_config = (crm_settings_instance().integration_settings or {}).get("AI", {})
    api_key = str(ai_config.get("apiKey") or "").strip() or getattr(settings, "ANTHROPIC_API_KEY", "") or os.environ.get("ANTHROPIC_API_KEY", "")
    ai_model = str(ai_config.get("model") or "").strip() or getattr(settings, "ANTHROPIC_MODEL", "claude-opus-4-8")
    if not api_key:
        return json_response(
            {"error": "no_key", "message": "AI не налаштований: додайте ключ Anthropic у Налаштування → AI."},
            status=503,
        )
    exceeded, budget_msg = ai_budget_status(ai_config)
    if exceeded:
        return json_response({"error": "budget", "message": budget_msg}, status=402)

    case = item.case
    ctx_lines = []
    if case:
        ctx_lines.append(f"Справа №{case.number}: {case.title}")
        if case.practice_area:
            ctx_lines.append(f"Галузь права: {case.practice_area}")
        parties = [p for p in (case.parties or []) if isinstance(p, dict) and p.get("name")]
        if parties:
            ctx_lines.append("Сторони: " + "; ".join(
                f"{p.get('name', '').strip()} ({p.get('status', '').strip()})".strip() for p in parties))
    context_line = "\n".join(ctx_lines) if ctx_lines else "Окремий документ поза справою."

    system_prompt = (
        "Ти — досвідчений український юрист-редактор, що вичитує процесуальні та адвокатські документи. "
        "Проаналізуй наданий документ: юридична коректність, реквізити, строки, посилання на норми права, "
        "повнота, внутрішні суперечності, ризики. "
        "Відповідай СУВОРО у форматі JSON без markdown і без будь-якого тексту поза JSON, за схемою: "
        '{"about":"1-2 речення, про що документ","findings":[{"severity":"high|medium|low",'
        '"title":"стисла назва зауваження","detail":"у чому проблема","fix":"конкретно що і як виправити"}],'
        '"conclusion":"загальний висновок, 1-2 речення"}. '
        "severity: high — помилка, що впливає на дійсність, строки чи права; medium — важливе уточнення; "
        "low — дрібне (стиль, друкарські помилки, оформлення). "
        "Не вигадуй фактів чи норм, яких немає в документі. Якщо документ коректний — залиш findings порожнім. "
        "Пиши українською мовою."
    )
    user_msg = (
        f"Контекст:\n{context_line}\n\n"
        f"Документ «{item.title}» (тип: {item.document_type or '—'}, статус: {item.status or '—'}).\n\n"
        f"Текст документа:\n{doc_text[:40000]}"
    )
    client = anthropic.Anthropic(api_key=api_key)
    try:
        response = client.messages.create(
            model=ai_model,
            max_tokens=4000,
            system=system_prompt,
            thinking={"type": "adaptive"},
            messages=[{"role": "user", "content": user_msg}],
        )
    except anthropic.AuthenticationError:
        return json_response({"error": "auth", "message": "AI-ключ Anthropic недійсний. Перевірте ключ у Налаштування → AI."}, status=503)
    except anthropic.RateLimitError:
        return json_response({"error": "rate_limit", "message": "Забагато запитів до AI за короткий час. Зачекайте кілька секунд і повторіть."}, status=429)
    except anthropic.APIStatusError as exc:
        text = str(getattr(exc, "message", "") or exc).lower()
        if any(word in text for word in ("credit balance", "billing", "quota", "insufficient")):
            return json_response({"error": "no_credits", "message": "Закінчилися кредити Anthropic. Поповніть рахунок на console.anthropic.com — і перевірка знову працюватиме."}, status=402)
        return json_response({"error": "api", "message": f"AI-сервіс повернув помилку ({exc.status_code}). Спробуйте пізніше."}, status=502)
    except Exception:
        return json_response({"error": "api", "message": "Не вдалося звернутися до AI-сервісу. Спробуйте пізніше."}, status=502)

    raw = "".join(
        getattr(block, "text", "") for block in response.content if getattr(block, "type", "") == "text"
    ).strip()
    result = _parse_ai_review_json(raw)

    usage = getattr(response, "usage", None)
    if usage is not None:
        AiUsage.objects.get_or_create(key="global")
        AiUsage.objects.filter(key="global").update(
            request_count=F("request_count") + 1,
            input_tokens=F("input_tokens") + (getattr(usage, "input_tokens", 0) or 0),
            output_tokens=F("output_tokens") + (getattr(usage, "output_tokens", 0) or 0),
            cache_read_tokens=F("cache_read_tokens") + (getattr(usage, "cache_read_input_tokens", 0) or 0),
            cache_write_tokens=F("cache_write_tokens") + (getattr(usage, "cache_creation_input_tokens", 0) or 0),
        )
    if case is not None:
        log_crm_action(request, AuditLog.Action.UPDATE, "case", case.number, case.title, f"AI-перевірка документа «{item.title}».")
    return json_response({
        "result": result,
        "document": {"id": item.id, "title": item.title, "chars": len(doc_text)},
    })


def serialize_ai_skill(skill):
    return {
        "areaKey": skill.area_key,
        "title": skill.title,
        "content": skill.content,
        "questions": skill.questions if isinstance(skill.questions, list) else [],
        "requestCount": skill.request_count,
        "updatedAt": skill.updated_at.isoformat() if skill.updated_at else "",
    }


@require_http_methods(["PUT", "OPTIONS"])
def ai_skill_questions_api(request, area_key):
    """Set the editable quick-question list for one area (chat composer chips)."""
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_ai", "Швидкі питання доступні адміністратору та адвокату.")
    if forbidden:
        return forbidden
    area_key = str(area_key or "").strip()[:64]
    if not area_key:
        return json_response({"error": "bad_key", "message": "Не вказано галузь."}, status=400)
    data = parse_body(request)
    raw = data.get("questions") if isinstance(data.get("questions"), list) else []
    questions = []
    for item in raw[:20]:
        text = str(item or "").strip()[:300]
        if text:
            questions.append(text)
    skill, _ = AiSkill.objects.get_or_create(area_key=area_key)
    skill.questions = questions
    skill.save(update_fields=["questions", "updated_at"])
    return json_response({"areaKey": area_key, "questions": questions})


@require_http_methods(["GET", "OPTIONS"])
def ai_skills_api(request):
    """List all bureau skills + real per-area stats (request counts, doc counts).

    This feeds the AI screen's cards with genuine numbers — no more hardcoded demo.
    """
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_ai", "База знань доступна адміністратору та адвокату.")
    if forbidden:
        return forbidden
    items = {skill.area_key: serialize_ai_skill(skill) for skill in AiSkill.objects.all()}
    doc_counts = {
        row["area_key"]: row["n"]
        for row in AiKnowledgeDoc.objects.values("area_key").annotate(n=Count("id"))
    }
    for area_key, count in doc_counts.items():
        items.setdefault(area_key, {"areaKey": area_key, "title": "", "content": "", "requestCount": 0, "updatedAt": ""})
        items[area_key]["docCount"] = count
    for payload in items.values():
        payload.setdefault("docCount", 0)
    return json_response({"results": items})


def extract_text_from_bytes(name, raw):
    """Extract plain text from raw file bytes, dispatched by extension.

    Supports .txt/.md (decoded), .docx (stdlib zip → document.xml), .pdf (pypdf).
    Returns (text, error_message). error_message is set on unsupported/failed types.
    """
    name = (name or "").lower()
    if name.endswith((".txt", ".md", ".markdown", ".text")):
        for encoding in ("utf-8", "cp1251", "latin-1"):
            try:
                return raw.decode(encoding), None
            except UnicodeDecodeError:
                continue
        return "", "Не вдалося прочитати текстовий файл."
    if name.endswith(".docx"):
        try:
            with ZipFile(BytesIO(raw)) as archive:
                xml = archive.read("word/document.xml").decode("utf-8", errors="ignore")
            # Paragraph breaks → newlines, then strip all remaining tags.
            xml = re.sub(r"</w:p>", "\n", xml)
            text = re.sub(r"<[^>]+>", "", xml)
            text = re.sub(r"[ \t]+", " ", text)
            return text.strip(), None
        except Exception:
            return "", "Не вдалося обробити файл .docx."
    if name.endswith(".pdf"):
        try:
            from pypdf import PdfReader
            reader = PdfReader(BytesIO(raw))
            text = "\n".join((page.extract_text() or "") for page in reader.pages)
            return text.strip(), None
        except Exception:
            return "", "Не вдалося обробити файл .pdf."
    return "", "Формат не підтримується. Дозволені: .txt, .md, .docx, .pdf."


def extract_text_from_upload(uploaded):
    """Extract plain text from an uploaded knowledge file (see extract_text_from_bytes)."""
    return extract_text_from_bytes(uploaded.name, uploaded.read())


def case_document_text(doc):
    """Best-effort plain text of a case document, for the AI помічник context.

    Prefers the stored `content` (in-app / ONLYOFFICE documents, HTML stripped);
    otherwise extracts from the attached file (.txt/.md/.docx/.pdf). Returns ""
    for external links or unreadable files — the caller still lists title/status.
    """
    content = (getattr(doc, "content", "") or "").strip()
    if content:
        if re.search(r"<[a-z/][^>]*>", content, re.I):  # looks like HTML → strip tags
            content = re.sub(r"<[^>]+>", " ", content)
            content = re.sub(r"[ \t]+", " ", content)
        return content.strip()
    file = getattr(doc, "file", None)
    if file and getattr(file, "name", ""):
        try:
            file.open("rb")
            raw = file.read()
        except Exception:
            return ""
        finally:
            try:
                file.close()
            except Exception:
                pass
        text, _error = extract_text_from_bytes(file.name, raw)
        return (text or "").strip()
    return ""


def serialize_knowledge_doc(doc):
    return {
        "id": doc.id,
        "areaKey": doc.area_key,
        "filename": doc.filename,
        "sizeChars": doc.size_chars,
        "uploadedAt": doc.uploaded_at.isoformat() if doc.uploaded_at else "",
    }


@require_http_methods(["GET", "POST", "OPTIONS"])
def ai_knowledge_api(request):
    """List (GET ?area=) or upload (POST multipart: area + file) knowledge docs."""
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_ai", "База знань доступна адміністратору та адвокату.")
    if forbidden:
        return forbidden
    if request.method == "GET":
        area_key = str(request.GET.get("area") or "").strip()[:64]
        docs = AiKnowledgeDoc.objects.filter(area_key=area_key) if area_key else AiKnowledgeDoc.objects.all()
        return json_response({"results": [serialize_knowledge_doc(doc) for doc in docs]})

    area_key = str(request.POST.get("area") or "").strip()[:64]
    if not area_key:
        return json_response({"error": "bad_area", "message": "Не вказано галузь."}, status=400)
    uploaded = request.FILES.get("file")
    if not uploaded:
        return json_response({"error": "no_file", "message": "Файл не завантажено."}, status=400)
    if uploaded.size > 10 * 1024 * 1024:
        return json_response({"error": "too_big", "message": "Файл завеликий (макс. 10 МБ)."}, status=400)
    text, error = extract_text_from_upload(uploaded)
    if error:
        return json_response({"error": "extract", "message": error}, status=400)
    if not text.strip():
        return json_response({"error": "empty", "message": "У файлі не знайдено тексту."}, status=400)
    doc = AiKnowledgeDoc.objects.create(
        area_key=area_key,
        filename=str(uploaded.name or "файл")[:255],
        content=text,
        size_chars=len(text),
    )
    log_crm_action(request, AuditLog.Action.CREATE, "settings", area_key, doc.filename, f"Додано файл-знання «{doc.filename}» ({area_key}).")
    return json_response(serialize_knowledge_doc(doc))


@require_http_methods(["DELETE", "OPTIONS"])
def ai_knowledge_detail_api(request, doc_id):
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_ai", "База знань доступна адміністратору та адвокату.")
    if forbidden:
        return forbidden
    AiKnowledgeDoc.objects.filter(pk=doc_id).delete()
    return json_response({"deleted": doc_id})


@require_http_methods(["POST", "OPTIONS"])
def ai_export_docx_api(request):
    """Build a .docx from an AI conversation (висновок) and return it for download.

    .txt/.md are generated client-side; only .docx needs the server's docx helpers.
    """
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_ai", "Експорт доступний адміністратору та адвокату.")
    if forbidden:
        return forbidden
    data = parse_body(request)
    title = str(data.get("title") or "Висновок AI-помічника")[:255]
    subtitle = str(data.get("subtitle") or "")[:500]
    elements = [docx_paragraph(title, bold=True, size=32, spacing_after=160)]
    if subtitle:
        elements.append(docx_paragraph(subtitle, size=20, spacing_after=240))
    for turn in (data.get("messages") or []):
        if not isinstance(turn, dict):
            continue
        text = str(turn.get("text") or "").strip()
        if not text:
            continue
        who = "Клієнт" if turn.get("role") == "user" else "AI-помічник"
        elements.append(docx_paragraph(who, bold=True, size=24, spacing_after=40))
        elements.append(docx_paragraphs(text, size=22, spacing_after=200))
    response = HttpResponse(
        docx_bytes(elements),
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    response["Content-Disposition"] = 'attachment; filename="ai-vysnovok.docx"'
    return response


def docx_elements_from_text(title, text):
    """Turn a plain / lightly-markdown AI draft into .docx elements (headings, bullets,
    stripped **bold**). Good enough for an editable draft the lawyer refines in ONLYOFFICE."""
    text = str(text or "")
    # The .docx must be the CLEAN document: drop a trailing "Що уточнити…" checklist that the
    # assistant appends after a «— — —» separator (it stays visible in the chat/preview, not here).
    body_lines = text.split("\n")
    for idx, line in enumerate(body_lines):
        if re.match(r"^\s*Що уточнити", line, re.I):
            while idx > 0 and re.match(r"^\s*(?:—\s*)+—?\s*$|^\s*-{2,}\s*$|^\s*$", body_lines[idx - 1]):
                idx -= 1
            text = "\n".join(body_lines[:idx]).rstrip()
            break
    elements = []
    if title:
        elements.append(docx_paragraph(title, bold=True, size=32, spacing_after=200))
    title_norm = (title or "").strip().lower()
    skipped_title_dup = False
    for raw_line in text.split("\n"):
        stripped = re.sub(r"^>\s?", "", raw_line.strip())  # drop markdown blockquote marker
        if not stripped:
            elements.append(docx_paragraph("", spacing_after=80))
            continue
        heading = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        # Skip the first body line if it just repeats the title we already rendered.
        if not skipped_title_dup and title_norm:
            candidate = (heading.group(2).strip() if heading else stripped).lower()
            if candidate == title_norm:
                skipped_title_dup = True
                continue
        if heading:
            skipped_title_dup = True
            elements.append(docx_paragraph(heading.group(2).strip(), bold=True, size=26, spacing_after=120))
            continue
        clean = re.sub(r"\*\*(.+?)\*\*", r"\1", stripped)      # drop bold markers
        clean = re.sub(r"^\s*[-*•]\s+", "• ", clean)            # normalize bullets
        elements.append(docx_paragraph(clean, spacing_after=110))
    return elements


@require_http_methods(["GET", "OPTIONS"])
def ai_document_index_api(request):
    """Compact index of the whole Документообіг the user may access (across all cases +
    standalone), for the AI chat «attach from Документообіг» picker. Only readable docs."""
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_ai", "AI-помічник доступний адміністратору та адвокату.")
    if forbidden:
        return forbidden
    items = accessible_document_queryset(request).select_related("case", "case__client").order_by("case__number", "folder", "title")
    results = []
    for doc in items:
        if not ((doc.file and doc.file.name) or (doc.content or "").strip()):
            continue  # skip external-link-only / empty docs — nothing for the AI to read
        results.append({
            "id": doc.id,
            "name": doc.title,
            "type": doc.document_type or "",
            "folder": doc.folder or "",
            "status": doc.status or "",
            "source": document_source_label(doc),
            "submitted": date_value(doc.submitted_at),
            "caseId": doc.case.number if doc.case else "",
            "caseTitle": doc.case.title if doc.case else "",
            "clientId": str(doc.case.client_id) if (doc.case and doc.case.client_id) else "",
            "clientName": doc.case.client.full_name if (doc.case and doc.case.client_id) else "",
        })
    return json_response({"results": results})


@require_http_methods(["POST", "OPTIONS"])
def ai_save_draft_api(request):
    """Save an AI chat draft as a real .docx CaseDocument in the case, then the frontend
    opens it in ONLYOFFICE. Lets the lawyer turn a чернетка into an editable document."""
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_documents", "Зберігати документи можуть адміністратор, адвокат або помічник.")
    if forbidden:
        return forbidden
    data = parse_body(request)
    text = str(data.get("text") or "").strip()
    if len(text) < 10:
        return json_response({"error": "empty", "message": "Замало тексту для документа."}, status=400)
    as_template = bool(data.get("asTemplate"))
    # Title: explicit, else best line — prefer a heading, skip placeholder/too-short lines.
    title = str(data.get("title") or "").strip()
    if not title:
        heading_title, plain_title = "", ""
        for line in text.split("\n"):
            stripped = line.strip()
            if not stripped:
                continue
            head = re.match(r"^#{1,4}\s+(.*)$", stripped)
            candidate = re.sub(r"^>\s?", "", (head.group(1) if head else stripped)).strip()
            if not candidate or len(candidate) < 4 or "{{" in candidate or "}}" in candidate:
                continue
            if head and not heading_title:
                heading_title = candidate
                break
            if not plain_title:
                plain_title = candidate
        title = (heading_title or plain_title)[:80]

    # Save as a reusable template in «Шаблони документів» (case-independent), immediately
    # usable in «Скласти документ (AI)». Placeholders {{...}} in the reply carry through.
    if as_template:
        title = title or "Шаблон AI"
        document = CaseDocument.objects.create(
            case=None,
            title=f"{title} (шаблон)"[:255],
            document_type="Шаблон",
            folder=TEMPLATE_FOLDER,
        )
        content = docx_bytes(docx_elements_from_text(title, text))
        document.file.save(safe_document_upload_name(document, document.title), ContentFile(content), save=True)
        log_crm_action(request, AuditLog.Action.CREATE, "document", document.id, document.title, f"AI-помічник зберіг шаблон «{document.title}».")
        return json_response(serialize_template(document, request))

    case_number = str(data.get("caseNumber") or "").strip()
    case = Case.objects.select_related("client").filter(number=case_number).first() if case_number else None
    if case_number and not case:
        return json_response({"error": "no_case", "message": "Справу не знайдено."}, status=404)
    if case:
        forbidden = require_case_access(request, case)
        if forbidden:
            return forbidden
    title = title or "Чернетка AI"
    folder = str(data.get("folder") or "").strip() or "Документи справи"
    today = date_value(timezone.localdate())
    document = CaseDocument.objects.create(
        case=case,
        title=(f"{title} · №{case.number}.docx" if case else f"{title}.docx")[:255],
        document_type="Чернетка",
        status="Чернетка",
        folder=folder,
        submitted_at=timezone.localdate(),
        comment="Чернетка, підготовлена AI-помічником.",
        history=[{"date": today, "kind": "ai_draft", "text": "Чернетку документа підготував AI-помічник."}],
    )
    content = docx_bytes(docx_elements_from_text(title, text))
    document.file.save(safe_document_upload_name(document, document.title), ContentFile(content), save=True)
    log_crm_action(request, AuditLog.Action.CREATE, "document", document.id, document.title, f"AI-помічник зберіг чернетку «{document.title}».")
    return json_response(serialize_document(document, request))


@require_http_methods(["GET", "OPTIONS"])
def ai_document_text_api(request, document_id):
    """Extracted plain text of a document — used to refresh the AI preview after the user
    edits the document in ONLYOFFICE (so the changes come back into the preview window)."""
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_ai", "AI-помічник доступний адміністратору та адвокату.")
    if forbidden:
        return forbidden
    item = CaseDocument.objects.filter(pk=document_id).select_related("case").first()
    if not item:
        return json_response({"error": "not_found", "message": "Документ не знайдено."}, status=404)
    forbidden = require_document_access(request, item)
    if forbidden:
        return forbidden
    return json_response({"text": case_document_text(item)})


@require_http_methods(["POST", "OPTIONS"])
def ai_docx_from_text_api(request):
    """Build a .docx from text and return it for download (the «Скачати на комп'ютер» action)."""
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_documents", "Дія доступна адміністратору, адвокату або помічнику.")
    if forbidden:
        return forbidden
    data = parse_body(request)
    text = str(data.get("text") or "").strip()
    if len(text) < 5:
        return json_response({"error": "empty", "message": "Замало тексту для документа."}, status=400)
    response = HttpResponse(
        docx_bytes(docx_elements_from_text("", text)),
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    response["Content-Disposition"] = 'attachment; filename="document.docx"'
    return response


@require_http_methods(["PUT", "DELETE", "OPTIONS"])
def ai_skill_detail_api(request, area_key):
    """Edit/append (PUT) or clear (DELETE) one area's skill."""
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_ai", "База знань доступна адміністратору та адвокату.")
    if forbidden:
        return forbidden
    area_key = str(area_key or "").strip()[:64]
    if not area_key:
        return json_response({"error": "bad_key", "message": "Не вказано галузь."}, status=400)

    if request.method == "DELETE":
        AiSkill.objects.filter(area_key=area_key).delete()
        return json_response({"deleted": area_key})

    data = parse_body(request)
    skill, _ = AiSkill.objects.get_or_create(area_key=area_key)
    skill.title = str(data.get("title") or skill.title or "")[:128]
    skill.content = str(data.get("content") or "")
    skill.save()
    log_crm_action(request, AuditLog.Action.UPDATE, "settings", area_key, skill.title, f"Оновлено навички AI-помічника: {skill.title or area_key}.")
    return json_response(serialize_ai_skill(skill))


@require_http_methods(["GET", "POST", "OPTIONS"])
def tasks_api(request):
    if request.method == "OPTIONS":
        return empty_response()
    if request.method == "POST":
        forbidden = require_permission(request, "manage_tasks", "Задачами можуть керувати адміністратор, адвокат або помічник.")
        if forbidden:
            return forbidden
        data = parse_body(request)
        forbidden = require_case_access(request, case_from_payload(data))
        if forbidden:
            return forbidden
        item = upsert_task(data)
        log_crm_action(request, AuditLog.Action.CREATE, "task", item.id, item.title, f"Створено задачу {item.title}.")
        return json_response(serialize_task(item))
    items = accessible_task_queryset(request).select_related("client", "case", "responsible").order_by("due_at", "id")
    return json_response({"results": [serialize_task(item) for item in items]})


@require_http_methods(["GET", "POST", "OPTIONS"])
def documents_api(request):
    if request.method == "OPTIONS":
        return empty_response()
    if request.method == "POST":
        forbidden = require_permission(request, "manage_documents", "Документами можуть керувати адміністратор, адвокат або помічник.")
        if forbidden:
            return forbidden
        data = parse_body(request)
        case = case_from_payload(data)
        if case:
            forbidden = require_case_access(request, case)
            if forbidden:
                return forbidden
        item = upsert_document(data)
        log_crm_action(request, AuditLog.Action.CREATE, "document", item.id, item.title, f"Створено документ {item.title}.")
        return json_response(serialize_document(item, request))
    items = accessible_document_queryset(request).select_related("case").order_by("case__number", "folder", "title")
    return json_response({"results": [serialize_document(item, request) for item in items]})


@require_http_methods(["GET", "PUT", "PATCH", "DELETE", "OPTIONS"])
def document_detail_api(request, document_id):
    if request.method == "OPTIONS":
        return empty_response()
    try:
        item = CaseDocument.objects.select_related("case").get(pk=document_id)
    except CaseDocument.DoesNotExist as exc:
        raise Http404("Document not found") from exc
    forbidden = require_document_access(request, item)
    if forbidden:
        return forbidden
    if request.method == "GET":
        return json_response(serialize_document(item, request))
    if request.method == "DELETE":
        forbidden = require_permission(request, "manage_documents", "Документами можуть керувати адміністратор, адвокат або помічник.")
        if forbidden:
            return forbidden
        if item.document_type == "Рахунок" and item.folder == "Фінансові документи":
            invoice_number = invoice_number_from_finance_document(item)
            if invoice_number:
                Invoice.objects.filter(case=item.case, number=invoice_number).delete()
        log_crm_action(request, AuditLog.Action.DELETE, "document", item.id, item.title, f"Видалено документ {item.title}.")
        item.delete()
        return json_response({"deleted": document_id})
    forbidden = require_permission(request, "manage_documents", "Документами можуть керувати адміністратор, адвокат або помічник.")
    if forbidden:
        return forbidden
    data = parse_body(request)
    target_case = case_from_payload(data, fallback=item.case)
    if target_case:
        forbidden = require_case_access(request, target_case)
        if forbidden:
            return forbidden
    updated = upsert_document(data, item)
    log_crm_action(request, AuditLog.Action.UPDATE, "document", updated.id, updated.title, f"Оновлено документ {updated.title}.")
    return json_response(serialize_document(updated, request))


@require_http_methods(["GET", "POST", "OPTIONS"])
def document_file_api(request, document_id):
    if request.method == "OPTIONS":
        return empty_response()
    try:
        item = CaseDocument.objects.select_related("case").get(pk=document_id)
    except CaseDocument.DoesNotExist as exc:
        raise Http404("Document not found") from exc
    if request.method == "GET":
        if not has_valid_document_file_token(request, item):
            forbidden = require_document_access(request, item)
            if forbidden:
                return forbidden
        if not item.file:
            raise Http404("Document file not found")
        return file_response(FileResponse(item.file.open("rb"), as_attachment=False, filename=os.path.basename(item.file.name)))
    forbidden = require_permission(request, "manage_documents", "Документами можуть керувати адміністратор, адвокат або помічник.")
    if forbidden:
        return forbidden
    forbidden = require_document_access(request, item)
    if forbidden:
        return forbidden
    uploaded = request.FILES.get("file")
    if not uploaded:
        return json_response({"error": "No file uploaded"}, status=400)
    item.file.save(safe_document_upload_name(item, uploaded.name), uploaded, save=True)
    history = item.history or []
    history.insert(0, {"date": date_value(timezone.localdate()), "text": f"Завантажено файл документа: {uploaded.name}."})
    item.history = history
    item.save(update_fields=["file", "history"])
    log_crm_action(request, AuditLog.Action.UPDATE, "document", item.id, item.title, f"Завантажено файл документа {item.title}.")
    return json_response(serialize_document(item, request))


@require_http_methods(["GET", "OPTIONS"])
def document_onlyoffice_config_api(request, document_id):
    """Build the ONLYOFFICE editor config server-side and sign it (the jwtSecret must never
    reach the browser). The frontend hands the returned object straight to DocsAPI.DocEditor."""
    if request.method == "OPTIONS":
        return empty_response()
    try:
        item = CaseDocument.objects.select_related("case").get(pk=document_id)
    except CaseDocument.DoesNotExist as exc:
        raise Http404("Document not found") from exc
    forbidden = require_document_access(request, item)
    if forbidden:
        return forbidden
    if not item.file:
        return json_response({"error": "Документ не має файлу для редагування."}, status=404)
    return json_response(build_onlyoffice_config(request, item, current_demo_user(request)))


@csrf_exempt
@require_http_methods(["POST", "OPTIONS"])
def document_onlyoffice_callback_api(request, document_id):
    if request.method == "OPTIONS":
        return empty_response()
    try:
        item = CaseDocument.objects.select_related("case").get(pk=document_id)
    except CaseDocument.DoesNotExist:
        return json_response({"error": 1}, status=404)
    try:
        payload = parse_body(request)
        # The callback is server-to-server (no session), so authenticate it with the ONLYOFFICE
        # HS256 JWT signed by the configured jwtSecret. Without a verified signature an anonymous
        # caller could overwrite any document and drive SSRF, so we refuse the callback whenever a
        # secret is configured, and in secured mode we require one outright.
        secret = onlyoffice_jwt_secret()
        if secret:
            verified = verify_onlyoffice_jwt(request, payload, secret)
            if verified is None:
                return json_response({"error": 1, "message": "Недійсний підпис callback."}, status=403)
            payload = verified
        elif getattr(settings, "CRM_REQUIRE_AUTH", False):
            return json_response({"error": 1, "message": "ONLYOFFICE JWT не налаштовано."}, status=403)
        status = int(payload.get("status", 0))
        if status in {2, 6} and payload.get("url"):
            if not is_safe_fetch_url(payload["url"]):
                return json_response({"error": 1, "message": "Недопустиме посилання на документ."}, status=400)
            content = fetch_remote_document(payload["url"])
            file_name = safe_document_upload_name(item, f"{item.title}.docx")
            item.file.save(file_name, ContentFile(content), save=False)
            item.status = item.status or "В роботі"
            history = item.history or []
            history.insert(0, {
                "date": date_value(timezone.localdate()),
                "text": "ONLYOFFICE зберіг нову версію документа."
            })
            item.history = history
            item.save()
        return json_response({"error": 0})
    except BadRequest:
        return json_response({"error": 1, "message": "Не вдалося завантажити документ."}, status=400)
    except Exception:
        return json_response({"error": 1}, status=500)


def _resolve_anthropic():
    """(api_key, model) з CRM-налаштувань → settings → env. Порожній ключ = AI не налаштований."""
    ai_config = (crm_settings_instance().integration_settings or {}).get("AI", {})
    api_key = str(ai_config.get("apiKey") or "").strip() or getattr(settings, "ANTHROPIC_API_KEY", "") or os.environ.get("ANTHROPIC_API_KEY", "")
    ai_model = str(ai_config.get("model") or "").strip() or getattr(settings, "ANTHROPIC_MODEL", "claude-opus-4-8")
    return api_key, ai_model


def assemble_case_context(case):
    """Стислий контекст справи для заповнення шаблону (сторони, клієнт, бюро, дата)."""
    lines = [f"Справа №{case.number}: {case.title}"]
    for label, attr in (("Галузь права", "practice_area"), ("Суд/орган", "court"),
                        ("Статус", "status"), ("Стадія", "stage")):
        value = str(getattr(case, attr, "") or "").strip()
        if value:
            lines.append(f"{label}: {value}")
    client = getattr(case, "client", None)
    if client:
        lines.append(f"Клієнт: {client.full_name}")
        contacts = [str(getattr(client, field, "") or "").strip() for field in ("phone", "email")]
        contacts = [c for c in contacts if c]
        if contacts:
            lines.append("Контакти клієнта: " + " · ".join(contacts))
        address = str(getattr(client, "address", "") or "").strip()
        if address:
            lines.append(f"Адреса клієнта: {address}")
    parties = [p for p in (getattr(case, "parties", None) or []) if isinstance(p, dict) and p.get("name")]
    if parties:
        lines.append("Сторони: " + "; ".join(
            f"{str(p.get('name', '')).strip()} ({str(p.get('status', '')).strip()})".strip() for p in parties))
    description = str(getattr(case, "description", "") or "").strip()
    if description:
        lines.append(f"Опис справи: {description[:2000]}")
    bureau = finance_bureau_details()
    lines.append(f"Адвокатське бюро (виконавець/представник): {bureau['name']}, {bureau['address']}, {bureau['phone']}, {bureau['email']}")
    lines.append(f"Сьогоднішня дата: {date_value(timezone.localdate())}")
    return "\n".join(lines)


def _parse_placeholder_values(raw, keys):
    """Розбирає JSON-мапу {плейсхолдер: значення} від моделі; толерантний до code-fence.
    Повертає dict лише з відомих ключів, значення приведені до рядка."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    data = None
    try:
        data = json.loads(text)
    except Exception:
        match = re.search(r"\{.*\}", text, re.S)
        if match:
            try:
                data = json.loads(match.group(0))
            except Exception:
                data = None
    values = {}
    if isinstance(data, dict):
        known = set(keys)
        for key, value in data.items():
            key = str(key).strip()
            if key in known:
                if isinstance(value, (str, int, float)):
                    values[key] = str(value)
                elif value is None:
                    values[key] = ""
                else:
                    values[key] = str(value)
    return values


def serialize_template(item, request=None):
    placeholders = []
    if item.file:
        try:
            item.file.open("rb")
            placeholders = docx_placeholder_names(item.file.read())
        except Exception:
            placeholders = []
        finally:
            try:
                item.file.close()
            except Exception:
                pass
    return {
        "id": item.id,
        "documentId": item.id,
        "title": item.title,
        # `name`/`fileUrl`/`onlyOfficeCallbackUrl` let the frontend open the template
        # itself in ONLYOFFICE for editing (same editor as regular documents).
        "name": item.title,
        "fileName": os.path.basename(item.file.name) if item.file else "",
        "fileUrl": document_file_url(request, item),
        "onlyOfficeCallbackUrl": document_callback_url(request, item),
        "placeholders": placeholders,
        "createdAt": item.created_at.isoformat() if item.created_at else "",
    }


@require_http_methods(["GET", "POST", "OPTIONS"])
def document_templates_api(request):
    """Зразки-шаблони документів (папка «Шаблони документів»): GET — перелік із полями
    {{плейсхолдерів}}; POST (multipart: file, title?) — завантажити новий .docx-шаблон."""
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_documents", "Шаблонами документів можуть керувати адміністратор, адвокат або помічник.")
    if forbidden:
        return forbidden
    if request.method == "GET":
        templates = CaseDocument.objects.filter(folder=TEMPLATE_FOLDER).order_by("title")
        return json_response({"results": [serialize_template(item, request) for item in templates]})

    uploaded = request.FILES.get("file")
    if not uploaded:
        return json_response({"error": "no_file", "message": "Файл шаблону не завантажено."}, status=400)
    if not str(uploaded.name or "").lower().endswith(".docx"):
        return json_response({"error": "bad_format", "message": "Шаблон має бути у форматі .docx."}, status=400)
    if uploaded.size > 10 * 1024 * 1024:
        return json_response({"error": "too_big", "message": "Файл завеликий (макс. 10 МБ)."}, status=400)
    raw = uploaded.read()
    title = str(request.POST.get("title") or "").strip() or re.sub(r"\.docx$", "", str(uploaded.name), flags=re.I)
    document = CaseDocument.objects.create(
        case=None,
        title=title[:255],
        document_type="Шаблон",
        folder=TEMPLATE_FOLDER,
    )
    document.file.save(safe_document_upload_name(document, uploaded.name), ContentFile(raw), save=True)
    log_crm_action(request, AuditLog.Action.CREATE, "document", document.id, document.title, f"Додано шаблон документа «{document.title}».")
    return json_response(serialize_template(document, request))


@require_http_methods(["DELETE", "OPTIONS"])
def document_template_detail_api(request, document_id):
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_documents", "Шаблонами документів можуть керувати адміністратор, адвокат або помічник.")
    if forbidden:
        return forbidden
    item = CaseDocument.objects.filter(pk=document_id, folder=TEMPLATE_FOLDER).first()
    if not item:
        return json_response({"error": "not_found", "message": "Шаблон не знайдено."}, status=404)
    log_crm_action(request, AuditLog.Action.DELETE, "document", item.id, item.title, f"Видалено шаблон документа «{item.title}».")
    item.delete()
    return json_response({"deleted": document_id})


@require_http_methods(["POST", "OPTIONS"])
def document_template_from_ai_api(request):
    """AI перетворює звичайний документ на багаторазовий ШАБЛОН: читає джерело (завантажений
    файл — multipart, або документ справи — JSON documentId), просить Claude замінити конкретні
    дані на поля {{...}}, зберігає як шаблон у «Шаблони документів». Щоб замовник не вставляв
    дужки вручну. Повертає serialize_template."""
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_documents", "Шаблонами документів можуть керувати адміністратор, адвокат або помічник.")
    if forbidden:
        return forbidden

    blocks, text, title_hint, err = [], "", "", None
    if request.content_type and request.content_type.startswith("multipart/"):
        uploaded = request.FILES.get("file")
        if not uploaded:
            return json_response({"error": "no_file", "message": "Файл не завантажено."}, status=400)
        blocks, text, err = ai_attachment_blocks(uploaded)
        title_hint = str(request.POST.get("title") or "").strip() or re.sub(r"\.[a-z0-9]+$", "", str(uploaded.name or ""), flags=re.I)
    else:
        data = parse_body(request)
        if str(data.get("text") or "").strip():
            # Raw text (e.g. from the AI preview window) → AI makes a template из нього.
            blocks, text, err = [], str(data.get("text")).strip(), None
            title_hint = str(data.get("title") or "").strip()
        else:
            doc = CaseDocument.objects.filter(pk=data.get("documentId")).select_related("case").first()
            if not doc:
                return json_response({"error": "no_doc", "message": "Документ не знайдено."}, status=404)
            forbidden = require_document_access(request, doc)
            if forbidden:
                return forbidden
            blocks, text, err = ai_attachment_blocks_from_document(doc)
            title_hint = str(data.get("title") or "").strip() or re.sub(r"\s*[\(\[]?\s*(шаблон|чернетка)\s*[\)\]]?\s*", " ", doc.title, flags=re.I).strip()
    if err:
        return json_response({"error": "attach", "message": err}, status=400)

    try:
        import anthropic
    except ImportError:
        return json_response({"error": "no_sdk", "message": "AI-бібліотека не встановлена на сервері."}, status=503)
    api_key, ai_model = _resolve_anthropic()
    if not api_key:
        return json_response({"error": "no_key", "message": "AI не налаштований: додайте ключ Anthropic у Налаштування → AI."}, status=503)
    exceeded, budget_msg = ai_budget_status()
    if exceeded:
        return json_response({"error": "budget", "message": budget_msg}, status=402)

    system_prompt = (
        "Ти — український юрист-асистент. Тобі дано документ-зразок. Створи з нього багаторазовий "
        "ШАБЛОН: заміни ВСІ конкретні дані (імена/ПІБ, назви організацій, дати, суми, адреси, номери "
        "справ і документів, реквізити) на поля-заповнювачі у подвійних фігурних дужках, напр. "
        "{{позивач}}, {{відповідач}}, {{суд}}, {{сума}}, {{дата}}, {{номер справи}}. Назви полів — "
        "зрозумілі, українською, малими літерами. Збережи структуру, розділи та формулювання документа. "
        "Загальні юридичні формулювання, посилання на статті та назви розділів НЕ замінюй на поля. "
        "Поверни ЛИШЕ готовий текст шаблону — без пояснень, коментарів і без markdown-огорожі."
    )
    instruction = "Створи багаторазовий шаблон із цього документа, замінивши конкретні дані на поля {{...}}."
    if blocks:
        content = list(blocks) + [{"type": "text", "text": instruction}]
    else:
        content = f"Ось текст документа-зразка:\n\n{text}\n\n{instruction}"

    client = anthropic.Anthropic(api_key=api_key)
    try:
        response = client.messages.create(
            model=ai_model,
            max_tokens=6000,
            system=system_prompt,
            thinking={"type": "adaptive"},
            messages=[{"role": "user", "content": content}],
        )
    except anthropic.AuthenticationError:
        return json_response({"error": "auth", "message": "AI-ключ Anthropic недійсний."}, status=503)
    except anthropic.RateLimitError:
        return json_response({"error": "rate_limit", "message": "Забагато запитів до AI. Зачекайте і повторіть."}, status=429)
    except anthropic.APIStatusError as exc:
        low = str(getattr(exc, "message", "") or exc).lower()
        if any(word in low for word in ("credit balance", "billing", "quota", "insufficient")):
            return json_response({"error": "no_credits", "message": "Закінчилися кредити Anthropic."}, status=402)
        return json_response({"error": "api", "message": f"AI-сервіс повернув помилку ({exc.status_code})."}, status=502)
    except Exception:
        return json_response({"error": "api", "message": "Не вдалося звернутися до AI-сервісу."}, status=502)

    template_text = "".join(getattr(b, "text", "") for b in response.content if getattr(b, "type", "") == "text").strip()
    template_text = re.sub(r"^```[a-zA-Z]*\n?", "", template_text)
    template_text = re.sub(r"\n?```$", "", template_text).strip()
    if len(template_text) < 20:
        return json_response({"error": "empty", "message": "AI не зміг сформувати шаблон із цього документа."}, status=422)

    title = (title_hint or "Шаблон AI").strip()[:80] or "Шаблон AI"
    # No title heading — the source document already carries its own title inside the text.
    document = CaseDocument.objects.create(case=None, title=f"{title} (шаблон)"[:255], document_type="Шаблон", folder=TEMPLATE_FOLDER)
    document.file.save(safe_document_upload_name(document, document.title), ContentFile(docx_bytes(docx_elements_from_text("", template_text))), save=True)

    usage = getattr(response, "usage", None)
    if usage is not None:
        AiUsage.objects.get_or_create(key="global")
        AiUsage.objects.filter(key="global").update(
            request_count=F("request_count") + 1,
            input_tokens=F("input_tokens") + (getattr(usage, "input_tokens", 0) or 0),
            output_tokens=F("output_tokens") + (getattr(usage, "output_tokens", 0) or 0),
            cache_read_tokens=F("cache_read_tokens") + (getattr(usage, "cache_read_input_tokens", 0) or 0),
            cache_write_tokens=F("cache_write_tokens") + (getattr(usage, "cache_creation_input_tokens", 0) or 0),
        )
    log_crm_action(request, AuditLog.Action.CREATE, "document", document.id, document.title, f"AI створив шаблон із документа: «{document.title}».")
    return json_response(serialize_template(document, request))


@require_http_methods(["POST", "OPTIONS"])
def document_assemble_api(request):
    """AI складає документ зі зразка: бере .docx-шаблон із плейсхолдерами {{...}},
    заповнює їх даними справи через Claude і зберігає готовий .docx у справу
    (редагується далі в ONLYOFFICE). Повертає серіалізований документ."""
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_documents", "Складати документи можуть адміністратор, адвокат або помічник.")
    if forbidden:
        return forbidden
    data = parse_body(request)
    template = CaseDocument.objects.filter(pk=data.get("templateId"), folder=TEMPLATE_FOLDER).first()
    if not template or not template.file:
        return json_response({"error": "no_template", "message": "Шаблон не знайдено або без файлу."}, status=404)
    case = Case.objects.select_related("client").filter(number=str(data.get("caseId") or "")).first()
    if not case:
        return json_response({"error": "no_case", "message": "Справу не знайдено."}, status=404)
    forbidden = require_case_access(request, case)
    if forbidden:
        return forbidden

    try:
        template.file.open("rb")
        raw = template.file.read()
    except Exception:
        return json_response({"error": "read", "message": "Не вдалося прочитати файл шаблону."}, status=500)
    finally:
        try:
            template.file.close()
        except Exception:
            pass

    placeholders = docx_placeholder_names(raw)
    values = {}
    if placeholders:
        try:
            import anthropic
        except ImportError:
            return json_response({"error": "no_sdk", "message": "AI-бібліотека не встановлена на сервері."}, status=503)
        api_key, ai_model = _resolve_anthropic()
        if not api_key:
            return json_response({"error": "no_key", "message": "AI не налаштований: додайте ключ Anthropic у Налаштування → AI."}, status=503)
        exceeded, budget_msg = ai_budget_status()
        if exceeded:
            return json_response({"error": "budget", "message": budget_msg}, status=402)

        template_text, _err = extract_text_from_bytes(template.file.name, raw)
        extra = str(data.get("instructions") or "").strip()
        system_prompt = (
            "Ти — український юрист-асистент, що заповнює шаблон документа даними справи. "
            "Тобі дають перелік плейсхолдерів (назв полів) і текст шаблону. "
            "Поверни СУВОРО JSON-обʼєкт без markdown і без тексту поза JSON, де КОЖЕН ключ — назва плейсхолдера "
            "рівно як надано (та сама мова та регістр), а значення — рядок, яким треба замінити це поле, українською мовою. "
            "Використовуй лише надані дані справи. Якщо для поля даних немає — постав порожній рядок \"\". "
            "Не вигадуй імен, сум, дат, номерів чи норм права, яких немає в контексті. "
            "Дати — у форматі ДД.ММ.РРРР. Не додавай ключів, яких немає в переліку."
        )
        user_msg = (
            f"Дані справи:\n{assemble_case_context(case)}\n\n"
            + (f"Додаткові вказівки: {extra}\n\n" if extra else "")
            + "Плейсхолдери, які треба заповнити (масив назв-ключів):\n"
            + json.dumps(placeholders, ensure_ascii=False)
            + f"\n\nТекст шаблону (для розуміння призначення полів):\n{(template_text or '')[:15000]}"
        )
        client = anthropic.Anthropic(api_key=api_key)
        try:
            response = client.messages.create(
                model=ai_model,
                max_tokens=4000,
                system=system_prompt,
                thinking={"type": "adaptive"},
                messages=[{"role": "user", "content": user_msg}],
            )
        except anthropic.AuthenticationError:
            return json_response({"error": "auth", "message": "AI-ключ Anthropic недійсний. Перевірте ключ у Налаштування → AI."}, status=503)
        except anthropic.RateLimitError:
            return json_response({"error": "rate_limit", "message": "Забагато запитів до AI за короткий час. Зачекайте кілька секунд і повторіть."}, status=429)
        except anthropic.APIStatusError as exc:
            text = str(getattr(exc, "message", "") or exc).lower()
            if any(word in text for word in ("credit balance", "billing", "quota", "insufficient")):
                return json_response({"error": "no_credits", "message": "Закінчилися кредити Anthropic. Поповніть рахунок на console.anthropic.com."}, status=402)
            return json_response({"error": "api", "message": f"AI-сервіс повернув помилку ({exc.status_code}). Спробуйте пізніше."}, status=502)
        except Exception:
            return json_response({"error": "api", "message": "Не вдалося звернутися до AI-сервісу. Спробуйте пізніше."}, status=502)

        raw_text = "".join(
            getattr(block, "text", "") for block in response.content if getattr(block, "type", "") == "text"
        ).strip()
        values = _parse_placeholder_values(raw_text, placeholders)

        usage = getattr(response, "usage", None)
        if usage is not None:
            AiUsage.objects.get_or_create(key="global")
            AiUsage.objects.filter(key="global").update(
                request_count=F("request_count") + 1,
                input_tokens=F("input_tokens") + (getattr(usage, "input_tokens", 0) or 0),
                output_tokens=F("output_tokens") + (getattr(usage, "output_tokens", 0) or 0),
                cache_read_tokens=F("cache_read_tokens") + (getattr(usage, "cache_read_input_tokens", 0) or 0),
                cache_write_tokens=F("cache_write_tokens") + (getattr(usage, "cache_creation_input_tokens", 0) or 0),
            )

    content = render_docx_template(raw, values)
    base_title = re.sub(r"\s*[\(\[]?\s*шаблон\s*[\)\]]?\s*$", "", template.title, flags=re.I).strip() or template.title
    today = date_value(timezone.localdate())
    document = CaseDocument.objects.create(
        case=case,
        title=f"{base_title} · №{case.number}.docx"[:255],
        document_type=template.document_type if template.document_type != "Шаблон" else "Документ",
        status="Чернетка",
        folder="Документи справи",
        submitted_at=timezone.localdate(),
        responsible_name=(getattr(getattr(case, "client", None), "manager", "") or ""),
        comment=f"Складено AI-помічником зі зразка «{template.title}».",
        history=[{"date": today, "kind": "ai_assembled", "text": f"Документ складено AI-помічником зі зразка «{template.title}»."}],
    )
    document.file.save(safe_document_upload_name(document, document.title), ContentFile(content), save=True)
    log_crm_action(request, AuditLog.Action.CREATE, "document", document.id, document.title, f"AI склав документ «{document.title}» зі зразка «{template.title}».")
    filled_count = sum(1 for key in placeholders if str(values.get(key, "")).strip())
    payload = serialize_document(document, request)
    payload["assembly"] = {
        "templateId": template.id,
        "templateTitle": template.title,
        "placeholders": placeholders,
        "filledCount": filled_count,
        "missing": [key for key in placeholders if not str(values.get(key, "")).strip()],
    }
    return json_response(payload)


@require_http_methods(["GET", "PUT", "PATCH", "DELETE", "OPTIONS"])
def task_detail_api(request, task_id):
    if request.method == "OPTIONS":
        return empty_response()
    try:
        item = Task.objects.select_related("client", "case", "responsible").get(pk=task_id)
    except Task.DoesNotExist as exc:
        raise Http404("Task not found") from exc
    if not accessible_task_queryset(request).filter(pk=item.pk).exists():
        return json_response({"error": "Forbidden", "message": "Немає доступу до цієї задачі."}, status=403)
    if request.method == "GET":
        return json_response(serialize_task(item))
    if request.method == "DELETE":
        forbidden = require_permission(request, "manage_tasks", "Задачами можуть керувати адміністратор, адвокат або помічник.")
        if forbidden:
            return forbidden
        log_crm_action(request, AuditLog.Action.DELETE, "task", item.id, item.title, f"Видалено задачу {item.title}.")
        item.delete()
        return json_response({"deleted": task_id})
    forbidden = require_permission(request, "manage_tasks", "Задачами можуть керувати адміністратор, адвокат або помічник.")
    if forbidden:
        return forbidden
    data = parse_body(request)
    forbidden = require_case_access(request, case_from_payload(data, fallback=item.case))
    if forbidden:
        return forbidden
    updated = upsert_task(data, item)
    log_crm_action(request, AuditLog.Action.UPDATE, "task", updated.id, updated.title, f"Оновлено задачу {updated.title}.")
    return json_response(serialize_task(updated))


@require_http_methods(["GET", "POST", "OPTIONS"])
def events_api(request):
    if request.method == "OPTIONS":
        return empty_response()
    if request.method == "POST":
        forbidden = require_permission(request, "manage_calendar", "Календарем можуть керувати адміністратор, адвокат або помічник.")
        if forbidden:
            return forbidden
        data = parse_body(request)
        if data.get("caseId"):
            forbidden = require_case_access(request, case_from_payload(data))
            if forbidden:
                return forbidden
        item = upsert_event(data)
        log_crm_action(request, AuditLog.Action.CREATE, "calendar_event", item.id, item.title, f"Створено подію календаря {item.title}.")
        return json_response(serialize_event(item))
    items = accessible_event_queryset(request).select_related("client", "case", "responsible").order_by("starts_at", "id")
    return json_response({"results": [serialize_event(item) for item in items]})


@require_http_methods(["GET", "PUT", "PATCH", "DELETE", "OPTIONS"])
def event_detail_api(request, event_id):
    if request.method == "OPTIONS":
        return empty_response()
    try:
        item = CalendarEvent.objects.select_related("client", "case", "responsible").get(pk=event_id)
    except CalendarEvent.DoesNotExist as exc:
        raise Http404("Event not found") from exc
    if not accessible_event_queryset(request).filter(pk=item.pk).exists():
        return json_response({"error": "Forbidden", "message": "Немає доступу до цієї події."}, status=403)
    if request.method == "GET":
        return json_response(serialize_event(item))
    if request.method == "DELETE":
        forbidden = require_permission(request, "manage_calendar", "Календарем можуть керувати адміністратор, адвокат або помічник.")
        if forbidden:
            return forbidden
        log_crm_action(request, AuditLog.Action.DELETE, "calendar_event", item.id, item.title, f"Видалено подію календаря {item.title}.")
        item.delete()
        return json_response({"deleted": event_id})
    forbidden = require_permission(request, "manage_calendar", "Календарем можуть керувати адміністратор, адвокат або помічник.")
    if forbidden:
        return forbidden
    data = parse_body(request)
    target_case = case_from_payload(data, fallback=item.case) if data.get("caseId") or item.case_id else None
    if target_case:
        forbidden = require_case_access(request, target_case)
        if forbidden:
            return forbidden
    updated = upsert_event(data, item)
    log_crm_action(request, AuditLog.Action.UPDATE, "calendar_event", updated.id, updated.title, f"Оновлено подію календаря {updated.title}.")
    return json_response(serialize_event(updated))


@require_http_methods(["GET", "POST", "OPTIONS"])
def finance_operations_api(request):
    if request.method == "OPTIONS":
        return empty_response()
    if request.method == "POST":
        forbidden = require_permission(request, "manage_finance", "Фінансами можуть керувати адміністратор або бухгалтер.")
        if forbidden:
            return forbidden
        data = parse_body(request)
        forbidden = require_case_access(request, case_from_payload(data))
        if forbidden:
            return forbidden
        result = create_finance_operation(data)
        operation = result.get("operation") or {}
        operation_title = operation.get("title") or "Фінансова операція"
        log_crm_action(
            request,
            AuditLog.Action.CREATE,
            "finance_operation",
            operation.get("id", ""),
            operation_title,
            f"Створено фінансову операцію: {operation_title}.",
        )
        return json_response(result)
    forbidden = require_permission(request, "view_finance", "Фінанси доступні адміністратору або бухгалтеру.")
    if forbidden:
        return forbidden
    return json_response({"results": finance_operations_payload(finance_cases_scope(request))})


@require_http_methods(["DELETE", "OPTIONS"])
def finance_operation_detail_api(request, operation_id):
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_finance", "Фінансами можуть керувати адміністратор або бухгалтер.")
    if forbidden:
        return forbidden
    try:
        operation_case = finance_operation_case(operation_id)
        if operation_case:
            forbidden = require_case_access(request, operation_case)
            if forbidden:
                return forbidden
        elif not user_can_see_all_cases(current_demo_user(request)):
            return json_response({"error": "Forbidden", "message": "Немає доступу до цієї фінансової операції."}, status=403)
        delete_finance_operation(operation_id)
    except (Payment.DoesNotExist, Expense.DoesNotExist, Invoice.DoesNotExist, CaseDocument.DoesNotExist) as exc:
        raise Http404("Finance operation not found") from exc
    log_crm_action(request, AuditLog.Action.DELETE, "finance_operation", operation_id, operation_id, f"Видалено фінансову операцію {operation_id}.")
    payload = {"deleted": operation_id}
    if operation_case:
        operation_case.refresh_from_db()
        payload["case"] = serialize_case(operation_case)
    return json_response(payload)


@require_GET
def finance_summary_api(request):
    forbidden = require_permission(request, "view_finance", "Фінанси доступні адміністратору або бухгалтеру.")
    if forbidden:
        return forbidden
    return json_response(finance_summary_payload(finance_cases_scope(request)))


@require_http_methods(["GET", "POST", "OPTIONS"])
def salaries_api(request):
    if request.method == "OPTIONS":
        return empty_response()
    if request.method == "POST":
        forbidden = require_permission(request, "manage_finance", "Фінансами можуть керувати адміністратор або бухгалтер.")
        if forbidden:
            return forbidden
        item = upsert_salary(parse_body(request))
        log_crm_action(request, AuditLog.Action.CREATE, "salary", item.id, item.employee_name, f"Нараховано зарплату: {item.employee_name}.")
        return json_response(serialize_salary(item))
    forbidden = require_permission(request, "view_finance", "Фінанси доступні адміністратору або бухгалтеру.")
    if forbidden:
        return forbidden
    return json_response({"results": [serialize_salary(item) for item in Salary.objects.all()]})


@require_http_methods(["PUT", "PATCH", "DELETE", "OPTIONS"])
def salary_detail_api(request, salary_id):
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_finance", "Фінансами можуть керувати адміністратор або бухгалтер.")
    if forbidden:
        return forbidden
    try:
        item = Salary.objects.get(pk=salary_pk_from_id(salary_id))
    except (Salary.DoesNotExist, ValueError) as exc:
        raise Http404("Salary not found") from exc
    if request.method == "DELETE":
        name = item.employee_name
        item.delete()
        log_crm_action(request, AuditLog.Action.DELETE, "salary", salary_id, name, f"Видалено нарахування зарплати: {name}.")
        return json_response({"deleted": salary_id})
    updated = upsert_salary(parse_body(request), item)
    log_crm_action(request, AuditLog.Action.UPDATE, "salary", updated.id, updated.employee_name, f"Оновлено зарплату: {updated.employee_name}.")
    return json_response(serialize_salary(updated))


@require_http_methods(["GET", "PUT", "POST", "OPTIONS"])
def document_archive_folders_api(request):
    if request.method == "OPTIONS":
        return empty_response()
    settings = crm_settings_instance()
    if request.method == "GET":
        return json_response({"folders": settings.document_archive_folders or []})
    forbidden = require_permission(request, "manage_documents", "Документами можуть керувати адміністратор, адвокат або помічник.")
    if forbidden:
        return forbidden
    payload = parse_body(request)
    folders = payload.get("folders")
    settings.document_archive_folders = folders if isinstance(folders, list) else []
    settings.save(update_fields=["document_archive_folders", "updated_at"])
    return json_response({"folders": settings.document_archive_folders})


@require_GET
def mailings_api(request):
    forbidden = require_permission(request, "manage_mailings", "Розсилками може керувати тільки користувач з доступом до розсилок.")
    if forbidden:
        return forbidden
    return json_response(mailing_payload())


@require_http_methods(["GET", "POST", "OPTIONS"])
def mailing_templates_api(request):
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_mailings", "Шаблонами розсилок може керувати тільки користувач з доступом до розсилок.")
    if forbidden:
        return forbidden
    if request.method == "POST":
        item = upsert_mailing_template(parse_body(request))
        log_crm_action(request, AuditLog.Action.CREATE, "mailing_template", item.id, item.title, f"Створено шаблон розсилки «{item.title}».")
        return json_response(serialize_mailing_template(item))
    return json_response({"results": mailing_payload()["templates"]})


@require_http_methods(["GET", "PUT", "PATCH", "DELETE", "OPTIONS"])
def mailing_template_detail_api(request, template_id):
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_mailings", "Шаблонами розсилок може керувати тільки користувач з доступом до розсилок.")
    if forbidden:
        return forbidden
    try:
        item = MessageTemplate.objects.get(pk=template_id)
    except MessageTemplate.DoesNotExist as exc:
        raise Http404("Mailing template not found") from exc
    if request.method == "GET":
        return json_response(serialize_mailing_template(item))
    if request.method == "DELETE":
        title = item.title
        item.delete()
        log_crm_action(request, AuditLog.Action.DELETE, "mailing_template", template_id, title, f"Видалено шаблон розсилки «{title}».")
        return json_response({"deleted": template_id})
    updated = upsert_mailing_template(parse_body(request), item)
    log_crm_action(request, AuditLog.Action.UPDATE, "mailing_template", updated.id, updated.title, f"Оновлено шаблон розсилки «{updated.title}».")
    return json_response(serialize_mailing_template(updated))


@require_http_methods(["GET", "POST", "OPTIONS"])
def mailing_campaigns_api(request):
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_mailings", "Розсилками може керувати тільки користувач з доступом до розсилок.")
    if forbidden:
        return forbidden
    if request.method == "POST":
        item = upsert_mailing_campaign(
            parse_body(request),
            author=current_demo_user(request),
            recipient_scope=accessible_client_queryset(request),
        )
        log_crm_action(request, AuditLog.Action.CREATE, "mailing_campaign", item.id, item.title, f"Створено розсилку «{item.title}».")
        return json_response(serialize_mailing_campaign(item))
    return json_response({"results": mailing_payload()["campaigns"]})


@require_http_methods(["GET", "PUT", "PATCH", "DELETE", "OPTIONS"])
def mailing_campaign_detail_api(request, campaign_id):
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_mailings", "Розсилками може керувати тільки користувач з доступом до розсилок.")
    if forbidden:
        return forbidden
    try:
        item = Campaign.objects.get(pk=campaign_id)
    except Campaign.DoesNotExist as exc:
        raise Http404("Mailing campaign not found") from exc
    if request.method == "GET":
        return json_response(serialize_mailing_campaign(item))
    if request.method == "DELETE":
        title = item.title
        item.delete()
        log_crm_action(request, AuditLog.Action.DELETE, "mailing_campaign", campaign_id, title, f"Видалено розсилку «{title}».")
        return json_response({"deleted": campaign_id})
    updated = upsert_mailing_campaign(
        parse_body(request),
        item,
        author=current_demo_user(request),
        recipient_scope=accessible_client_queryset(request),
    )
    log_crm_action(request, AuditLog.Action.UPDATE, "mailing_campaign", updated.id, updated.title, f"Оновлено розсилку «{updated.title}».")
    return json_response(serialize_mailing_campaign(updated))


@require_http_methods(["POST", "OPTIONS"])
def mailing_campaign_send_api(request, campaign_id):
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_mailings", "Відправкою розсилок може керувати тільки користувач з доступом до розсилок.")
    if forbidden:
        return forbidden
    try:
        item = Campaign.objects.prefetch_related("deliveries__client").get(pk=campaign_id)
    except Campaign.DoesNotExist as exc:
        raise Http404("Mailing campaign not found") from exc
    sent_count = send_campaign_deliveries(item)
    item = Campaign.objects.prefetch_related("deliveries__client").get(pk=campaign_id)
    log_crm_action(
        request,
        AuditLog.Action.UPDATE,
        "mailing_campaign",
        item.id,
        item.title,
        f"Запущено mock-відправку розсилки «{item.title}»: відправлено {sent_count} доставок.",
        metadata={"sent": sent_count, "deliveryStats": campaign_delivery_stats(item)},
    )
    return json_response({"campaign": serialize_mailing_campaign(item), "sent": sent_count})


@require_http_methods(["GET", "PUT", "PATCH", "OPTIONS"])
def mailing_delivery_detail_api(request, delivery_id):
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_mailings", "Доставками розсилок може керувати тільки користувач з доступом до розсилок.")
    if forbidden:
        return forbidden
    try:
        item = MessageDelivery.objects.select_related("client", "campaign").get(pk=delivery_id)
    except MessageDelivery.DoesNotExist as exc:
        raise Http404("Mailing delivery not found") from exc
    if request.method == "GET":
        return json_response({"delivery": serialize_message_delivery(item), "campaign": serialize_mailing_campaign(item.campaign)})
    updated = update_message_delivery(parse_body(request), item)
    log_crm_action(
        request,
        AuditLog.Action.UPDATE,
        "mailing_delivery",
        updated.id,
        f"{updated.client.full_name} · {updated.channel}",
        f"Оновлено доставку розсилки «{updated.campaign.title}»: {updated.client.full_name}, {updated.channel}, {DELIVERY_STATUS_LABELS.get(updated.status, updated.status)}.",
    )
    campaign = Campaign.objects.prefetch_related("deliveries__client").get(pk=updated.campaign_id)
    return json_response({"delivery": serialize_message_delivery(updated), "campaign": serialize_mailing_campaign(campaign)})


@require_http_methods(["GET", "POST", "OPTIONS"])
def mailing_automation_rules_api(request):
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_mailings", "Автоматизацією розсилок може керувати тільки користувач з доступом до розсилок.")
    if forbidden:
        return forbidden
    ensure_default_automation_rules()
    if request.method == "POST":
        item = upsert_automation_rule(parse_body(request))
        log_crm_action(request, AuditLog.Action.CREATE, "mailing_automation", item.id, item.title, f"Створено правило автоматизації «{item.title}».")
        return json_response(serialize_automation_rule(item))
    return json_response({"results": mailing_payload()["automationRules"]})


@require_http_methods(["GET", "PUT", "PATCH", "DELETE", "OPTIONS"])
def mailing_automation_rule_detail_api(request, rule_id):
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_mailings", "Автоматизацією розсилок може керувати тільки користувач з доступом до розсилок.")
    if forbidden:
        return forbidden
    try:
        item = AutomationRule.objects.get(pk=rule_id)
    except AutomationRule.DoesNotExist as exc:
        raise Http404("Mailing automation rule not found") from exc
    if request.method == "GET":
        return json_response(serialize_automation_rule(item))
    if request.method == "DELETE":
        title = item.title
        item.delete()
        log_crm_action(request, AuditLog.Action.DELETE, "mailing_automation", rule_id, title, f"Видалено правило автоматизації «{title}».")
        return json_response({"deleted": rule_id})
    updated = upsert_automation_rule(parse_body(request), item)
    log_crm_action(request, AuditLog.Action.UPDATE, "mailing_automation", updated.id, updated.title, f"Оновлено правило автоматизації «{updated.title}».")
    return json_response(serialize_automation_rule(updated))


@require_http_methods(["GET", "POST", "OPTIONS"])
def demo_data_api(request):
    if request.method == "OPTIONS":
        return empty_response()
    if request.method == "GET":
        return json_response(demo_data_status_payload())

    forbidden = require_demo_admin(request)
    if forbidden:
        return forbidden

    action = parse_body(request).get("action")
    if action == "clear":
        clear_crm_business_data()
        log_crm_action(request, AuditLog.Action.SYSTEM, "demo_data", "clear", "Демо-дані", "Демо-дані очищено.")
        return json_response({"demoData": demo_data_status_payload(), "message": "Демо-дані очищено."})
    if action == "restore":
        clear_crm_business_data()
        call_command("seed_demo", verbosity=0)
        log_crm_action(request, AuditLog.Action.SYSTEM, "demo_data", "restore", "Демо-дані", "Демо-дані відновлено.")
        return json_response({"demoData": demo_data_status_payload(), "message": "Демо-дані відновлено."})
    if action == "import_snapshot":
        result = import_snapshot_payload(parse_body(request).get("snapshot") or {})
        if result.get("error"):
            return json_response({"error": "Invalid snapshot", "message": result["error"]}, status=400)
        summary = result["summary"]
        imported_total = sum(value for key, value in summary.items() if key != "skipped" and isinstance(value, int))
        log_crm_action(
            request,
            AuditLog.Action.SYSTEM,
            "snapshot",
            "import",
            "JSON-копія CRM",
            f"Імпортовано JSON-копію CRM: {imported_total} записів.",
            metadata=summary,
        )
        return json_response({
            "summary": summary,
            "demoData": demo_data_status_payload(),
            "message": "JSON-копію імпортовано в серверну базу.",
        })
    return json_response({"error": "Unsupported action"}, status=400)


@require_http_methods(["GET", "DELETE", "OPTIONS"])
def audit_logs_api(request):
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_users", "Журнал дій доступний тільки адміністратору.")
    if forbidden:
        return forbidden
    if request.method == "DELETE":
        deleted_count, _deleted_by_model = AuditLog.objects.all().delete()
        return json_response({"results": [], "deleted": deleted_count})
    try:
        limit = max(1, min(int(request.GET.get("limit", 50)), 100))
    except ValueError:
        limit = 50
    return json_response({"results": recent_audit_logs(limit)})


@require_http_methods(["GET", "PUT", "PATCH", "OPTIONS"])
def settings_api(request):
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_users", "Налаштування доступні тільки адміністратору.")
    if forbidden:
        return forbidden

    settings = crm_settings_instance()
    if request.method == "GET":
        return json_response({"settings": serialize_crm_settings(settings)})

    payload = parse_body(request)
    settings = apply_crm_settings_payload(settings, payload.get("settings") or payload)
    log_crm_action(
        request,
        AuditLog.Action.UPDATE,
        "settings",
        "global",
        "Налаштування CRM",
        "Оновлено налаштування бюро, інтеграцій та сповіщень.",
        metadata=serialize_crm_settings(settings),
    )
    return json_response({
        "settings": serialize_crm_settings(settings),
        "auditLogs": recent_audit_logs(),
    })


@require_http_methods(["GET", "POST", "OPTIONS"])
def settings_provider_status_api(request):
    if request.method == "OPTIONS":
        return empty_response()
    forbidden = require_permission(request, "manage_users", "Перевірка інтеграцій доступна тільки адміністратору.")
    if forbidden:
        return forbidden

    if request.method == "GET":
        return json_response({"providerStatus": mailing_provider_status_payload()})

    payload = parse_body(request)
    channel = str(payload.get("channel") or "").strip()
    settings = serialize_crm_settings()
    result = test_provider_channel(channel, settings["integrations"], settings["integrationSettings"])
    log_crm_action(
        request,
        AuditLog.Action.SYSTEM,
        "settings",
        f"provider:{channel or 'unknown'}",
        "Перевірка інтеграції",
        f"Тест {channel or 'каналу'} через mock-провайдер: {result.status}.",
        metadata={"channel": channel, "provider": result.provider, "ok": result.ok, "error": result.error},
    )
    return json_response({
        "result": {
            "channel": channel,
            "provider": result.provider,
            "ok": result.ok,
            "status": result.status,
            "error": result.error,
        },
        "providerStatus": mailing_provider_status_payload(),
        "auditLogs": recent_audit_logs(),
    })


@ensure_csrf_cookie
@require_GET
def bootstrap_api(_request):
    current_user = current_demo_user(_request)
    user_permissions = permissions_for_user(current_user)
    can_see_finance = "view_finance" in user_permissions
    can_manage_users = "manage_users" in user_permissions
    clients = accessible_client_queryset(_request).prefetch_related("communications", "cases").order_by("full_name")
    cases = accessible_case_queryset(_request).select_related("client", "responsible").prefetch_related(
        "documents",
        "tasks",
        "events",
        "team_members",
    ).order_by("client__full_name", "opened_at")
    tasks = accessible_task_queryset(_request).select_related("client", "case", "responsible").order_by("due_at", "id")
    events = accessible_event_queryset(_request).select_related("client", "case", "responsible").order_by("starts_at", "id")
    finance_cases = finance_cases_scope(_request)
    return json_response({
        "session": session_payload(_request),
        "currentUser": serialize_system_user(current_user) if current_user else None,
        # Don't ship the full staff directory to non-admins — only their own profile.
        "settingsUsers": [serialize_system_user(user) for user in system_users_queryset()]
            if can_manage_users
            else ([serialize_system_user(current_user)] if current_user else []),
        "clients": [serialize_client(item) for item in clients],
        "cases": [serialize_case(item, include_finance=can_see_finance) for item in cases],
        "tasks": [serialize_task(item) for item in tasks],
        "events": [serialize_event(item) for item in events],
        "financeOperations": finance_operations_payload(finance_cases) if can_see_finance else [],
        "salaries": [serialize_salary(item) for item in Salary.objects.all()] if can_see_finance else [],
        "finance": finance_summary_payload(finance_cases) if can_see_finance else empty_finance_summary_payload(),
        "mailing": mailing_payload() if "manage_mailings" in permissions_for_user(current_user) else {},
        # Every signed-in user loads this payload, so integration secrets go to admins only.
        "settings": serialize_crm_settings() if can_manage_users else without_integration_secrets(serialize_crm_settings()),
        "auditLogs": recent_audit_logs() if "manage_users" in permissions_for_user(current_user) else [],
        "meta": {
            "clients": clients.count(),
            "cases": cases.count(),
            "tasks": tasks.count(),
            "events": events.count(),
            "demoData": demo_data_status_payload(),
        },
    })
