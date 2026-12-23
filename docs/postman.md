# Platform API in Postman

The API lives only on the admin host: `http://admin.localhost:8741/api/platform/v1/`. The same path on a school host (`sunrise.localhost`, `lakeview.localhost`) returns 404.

Panel pages and these endpoints call the same functions in `karobapaar/platform/services.py`.

## 1. Create a token

1. Open http://admin.localhost:8741/ and sign in as `super` with the password printed by `python manage.py seed` (shown once).
2. Only if `KAROBAPAAR_REQUIRE_OTP=1`: enter the authenticator code printed by the same seed run (or a backup code).
3. Open **API tokens** and create a token. Copy it immediately. It is not shown again, and only its hash is stored.
4. A token lasts 90 days unless you revoke it. With two-factor on, creating one needs a session that has passed the authenticator step. The API itself cannot mint tokens.

## 2. Import the schema

1. In Postman, choose **Import** and paste:

   `http://admin.localhost:8741/api/platform/v1/schema/`

2. That URL refuses a request with no credential. Either:
   - send `Authorization: Bearer <token>` when Postman fetches the URL, or
   - download the schema while signed in (the schema view also accepts the platform session) and import the file.
3. The schema is OpenAPI from drf-spectacular. Set the collection variable or the request auth type to **Bearer Token** and paste the token. Do not put the token in the URL.

Example:

```http
GET /api/platform/v1/schools/ HTTP/1.1
Host: admin.localhost:8741
Authorization: Bearer <token>
Accept: application/json
```

A missing, revoked, or expired token is refused. A token sent to a school host never reaches the API.

## 3. Calls

| Action | Method and path | Body |
| --- | --- | --- |
| List schools | `GET /api/platform/v1/schools/` | |
| Create a school and its first admin | `POST /api/platform/v1/schools/` | `{"name": "North Ridge", "slug": "north-ridge"}` |
| One school | `GET /api/platform/v1/schools/<id>/` | |
| Update name, notes, or grace days | `PATCH /api/platform/v1/schools/<id>/` | `{"name": "North Ridge School", "notes": "", "grace_days": 14}` |
| Suspend | `POST /api/platform/v1/schools/<id>/suspend/` | |
| Reactivate | `POST /api/platform/v1/schools/<id>/reactivate/` | |
| Mark as paid | `POST /api/platform/v1/schools/<id>/mark-paid/` | `{"amount": "12000.00", "reference": "NEFT-1044", "months": 12}` |
| Payments | `GET /api/platform/v1/schools/<id>/payments/` | |
| Users | `GET /api/platform/v1/schools/<id>/users/` | |
| Create a user | `POST /api/platform/v1/schools/<id>/users/` | `{"role": "teacher", "full_name": "Asha Rao", "email": "", "phone": ""}` |
| Deactivate / reactivate | `POST /api/platform/v1/users/<id>/deactivate/` or `.../reactivate/` | |
| Reset password | `POST /api/platform/v1/users/<id>/reset-password/` | |
| Audit | `GET /api/platform/v1/audit-events/?school=<id>` | |

Roles for a new user: `admin`, `coordinator`, `management`, `teacher`, `parent`. The username is generated. Create-school and reset-password return the temporary password once in the JSON body. It is not written to the audit row.

`mark-paid` needs a platform superuser, or a support user with `can_record_payment`. Support without that permission gets 403.

Create user, reset password, and mark-paid are limited more tightly than the other calls (10 per minute on top of 60 per minute per token). A limit response is HTTP 429 with `{"detail": "Too many requests. Wait a minute and try again."}`.

Every call that changes data writes a platform audit event with source `api` and the token id. List them from the audit endpoint or from **Audit** in the panel.
