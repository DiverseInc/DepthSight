import logging
import os
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, status, Request
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.ext.asyncio import AsyncSession

from google.oauth2 import id_token
from google.auth.transport import requests as google_requests

from .. import crud, schemas, security
from ..database import get_db
from ..audit_logger import audit_logger, get_client_ip, get_user_agent
from ..gamification import check_and_grant_retroactive_achievements
from .. import google_signin
from ..plans import plans_config
from ..rate_limit import (
    get_login_limit_value,
    get_refresh_limit_value,
    get_register_limit_value,
    limiter,
)

logger = logging.getLogger(__name__)


# --- Welcome email helper (non-blocking) -----------------------------------
def _send_welcome_email(user) -> None:
    """
    Send the post-signup welcome email.

    Best-effort: any SMTP / config failure is logged and swallowed so it
    never blocks the auth flow. The user has already been created and can
    log in even if their welcome email fails to send.

    Email body is built from WELCOME_EMAIL_TEMPLATE (env-overridable) so
    operators can rebrand without code changes. A sensible default that
    mirrors `DepthSight - Client Onboarding Materials.md` §1 is provided.
    """
    from ..email_utils import send_email

    frontend_url = os.getenv("FRONTEND_BASE_URL", "https://depthsight.diverseinc.net")
    first_name = (
        (user.full_name.split(" ")[0] if getattr(user, "full_name", None) else None)
        or user.username
    )

    subject = "Welcome to DepthSight — your first trade in 10 minutes"
    body = os.getenv(
        "WELCOME_EMAIL_TEMPLATE",
        (
            "<html><body style=\"font-family:-apple-system,Segoe UI,Roboto,Helvetica,"
            "Arial,sans-serif;color:#0f172a;max-width:600px;margin:0 auto;\">"
            f"<h2 style=\"color:#3730a3;\">Welcome to DepthSight, {first_name}!</h2>"
            "<p>Automated crypto trading, built for people who want results, not configuration.</p>"
            "<p>Here's your fast path to your first trade:</p>"
            "<ol>"
            f"<li><b>Log in</b> at <a href=\"{frontend_url}/login\">{frontend_url}/login</a></li>"
            "<li>Open the <b>Hub</b> in the sidebar and pick a strategy (RSI Breakout v2 is the most popular)</li>"
            "<li>Click <b>Use Template</b> &mdash; the strategy loads in your editor</li>"
            "<li>Try the <b>AI Co-pilot</b>: type a strategy idea, hit Generate</li>"
            "<li>Set mode to <b>Paper</b> and click Start (10K fake USDT, no real money)</li>"
            "<li>Connect your exchange (Settings &rarr; API Keys) when you're ready</li>"
            "</ol>"
            "<p>The whole flow takes about 10 minutes. Reply to this email if you get stuck &mdash; "
            "I read every one.</p>"
            "<p style=\"color:#64748b;font-size:12px;margin-top:24px;\">"
            "Demo account if you want to poke around first: "
            "<code>alex_trader</code> / <code>DemoPassword123!</code></p>"
            "</body></html>"
        ),
    )

    try:
        send_email(user.email, subject, body)
        logger.info(f"Welcome email sent to {user.email}")
    except Exception as e:
        # Non-blocking: log and move on. User is already created.
        logger.warning(
            f"Welcome email NOT sent to {user.email}: {type(e).__name__}: {e}. "
            "(SMTP likely not configured; user can still log in.)"
        )


# --- Onboarding sequence scheduler (non-blocking) ------------------------
def _schedule_onboarding_sequence(user_id: int) -> None:
    """
    Queue the 7-email onboarding sequence for this user.

    Best-effort: any Celery/Redis failure is logged and swallowed so it
    never blocks the auth flow. The user is already created and can log in
    even if scheduling fails.

    Each email is its own Celery task (`api.onboarding_emails.send_onboarding_email`)
    scheduled at signup + N days. The task self-skips paper-nag content once
    the user goes live.
    """
    try:
        from ..onboarding_emails import schedule_onboarding_sequence

        schedule_onboarding_sequence(user_id)
        logger.info(f"Onboarding sequence scheduled for user {user_id}")
    except Exception as e:
        logger.warning(
            f"Onboarding sequence NOT scheduled for user {user_id}: "
            f"{type(e).__name__}: {e}. (Celery likely unavailable; "
            f"user can still log in.)"
        )


# The routes below are rate limited by the ONE limiter in this process, which
# lives in `api/rate_limit.py` and is keyed on the real customer address (see
# `api/rate_limit_key.py`). It cannot live in `api/depthsight_api.py` and be
# imported from here: that module imports this one while it is still being
# imported, so the limiter would not exist yet when the decorators below run.
#
# A route asks for a NAME ("login", "refresh", "register"), never a value. A
# value where a name belongs ("3/minute") misses the lookup and the route runs
# on the generic default instead, which is how the register route's declared
# "3/minute" protection ended up not in effect at all.
#
# The Google sign-in route keeps the limit it has today: NONE. It carried
# `get_limit_value("10/minute")` on this module's old `MockLimiter`, whose
# `limit()` returned the function unchanged -- so the decorator never did
# anything and the route has never been throttled. Pointing it at the real
# limiter would give it a limit it does not have today, and this change is not
# allowed to alter another route's limit, so it stays explicitly unthrottled
# here. Giving it the "10/minute" it declares is a separate decision.
class _UnlimitedLimiter:
    """A limiter that applies no limit, for the routes that have none today."""

    def limit(self, *args, **kwargs):
        return lambda func: func


unlimited_limiter = _UnlimitedLimiter()

auth_router = APIRouter(
    prefix="/api/v1/auth",
    tags=["Auth"],
)

auth_root_router = APIRouter(tags=["Auth"])


@auth_root_router.post("/auth/token", response_model=schemas.LoginResponse)
@limiter.limit(get_login_limit_value)
# Login brute-force attack protection
async def login_for_access_token(
    request: Request,  # Required for slowapi
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: AsyncSession = Depends(get_db),
):
    user_db = await crud.get_user_by_username(db, username=form_data.username)
    if not user_db or not security.verify_password(
        form_data.password, user_db.hashed_password
    ):
        # Log failed login attempt
        audit_logger.login_failed(
            username=form_data.username,
            ip_address=get_client_ip(request),
            user_agent=get_user_agent(request),
            reason="Invalid credentials" if not user_db else "Wrong password",
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user_db.is_active:
        audit_logger.login_failed(
            username=form_data.username,
            ip_address=get_client_ip(request),
            user_agent=get_user_agent(request),
            reason="Account inactive",
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Inactive user. Please confirm your email.",
        )

    access_token_expires = timedelta(minutes=security.ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = security.create_access_token(
        data={"sub": user_db.username}, expires_delta=access_token_expires
    )

    refresh_token_expires = timedelta(minutes=security.REFRESH_TOKEN_EXPIRE_MINUTES)
    refresh_token = security.create_refresh_token(
        data={"sub": user_db.username}, expires_delta=refresh_token_expires
    )

    token_data = schemas.Token(
        access_token=access_token, refresh_token=refresh_token, token_type="bearer"
    )

    # 1. Check and grant retroactive achievements
    await check_and_grant_retroactive_achievements(db, user_db.id)

    # 2. Force commit changes in DB to get actual state
    await db.commit()

    # 3. Refresh user_db object from DB to fetch new XP and level
    await db.refresh(user_db)

    # 4. Now create user_data from refreshed object
    user_data = schemas.User.model_validate(user_db)

    # 5. Log successful login
    audit_logger.login_success(
        user_id=user_db.id,
        username=user_db.username,
        ip_address=get_client_ip(request),
        user_agent=get_user_agent(request),
    )

    return schemas.LoginResponse(token=token_data, user=user_data)


@auth_router.post("/google", response_model=schemas.LoginResponse)
@unlimited_limiter.limit()
async def google_login(
    request: Request,
    payload: schemas.GoogleLoginRequest,
    db: AsyncSession = Depends(get_db),
):
    google_client_id = os.getenv("GOOGLE_CLIENT_ID")
    if not google_client_id:
        logger.error("GOOGLE_CLIENT_ID is not configured on the backend.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Google Authentication is not configured on the server.",
        )

    # The digest identifies this attempt without being usable as a
    # credential. It is the ONLY thing about the token that is ever written
    # to a log.
    token_digest = google_signin.token_digest(payload.token)

    try:
        idinfo = id_token.verify_oauth2_token(
            payload.token, google_requests.Request(), google_client_id
        )

        if idinfo["iss"] not in ["accounts.google.com", "https://accounts.google.com"]:
            raise ValueError("Wrong issuer.")

        email = idinfo.get("email")
        if not email:
            raise ValueError("Email not found in Google token.")

    except Exception as e:
        # NEVER write the token to a log, and NEVER write any prefix of it.
        #
        # The exception message is NOT safe to log: google-auth raises
        #   MalformedError("Wrong number of segments in token: b'<the token>'")
        # (google/auth/jwt.py:_unverified_decode), so `e` carries the raw
        # bearer credential. Only the exception TYPE and the truncated sha256
        # digest are written.
        logger.warning(
            "Failed to verify Google token (sha256:%s): %s",
            token_digest[:16],
            type(e).__name__,
        )
        audit_logger.login_failed(
            username=f"google_{token_digest[:12]}",
            ip_address=get_client_ip(request),
            user_agent=get_user_agent(request),
            reason="Invalid Google token",
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Google token",
        )

    # ONE redirect, ONE session.
    #
    # The one-time value the client generated is consumed here, exactly once.
    # A second attempt with the same value -- a remount, a reload, a second
    # tab that received the same redirect -- is refused instead of minting a
    # second session. The credential is consumed by its digest as well, so a
    # replayed credential is refused too, and so a client that sends no
    # one-time value at all (the PWA popup flow) is covered as well.
    consumed_values = [google_signin.credential_value(token_digest)]
    if payload.signin_nonce:
        consumed_values.append(google_signin.nonce_value(payload.signin_nonce))

    if not await google_signin.consume_once(db, consumed_values):
        audit_logger.login_failed(
            username=f"google_{token_digest[:12]}",
            ip_address=get_client_ip(request),
            user_agent=get_user_agent(request),
            reason="Google sign-in attempt already used",
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This sign-in has already been used. Please sign in again.",
        )

    user_db = await crud.get_user_by_email(db, email=email)
    if not user_db:
        username = email.split("@")[0]
        base_username = username
        counter = 1
        while await crud.get_user_by_username(db, username=username):
            username = f"{base_username}_{counter}"
            counter += 1

        user_db = await crud.create_oauth_user(db, email=email, username=username)
        logger.info(f"Created new Google OAuth user: {username} ({email})")

    if not user_db.is_active:
        audit_logger.login_failed(
            username=user_db.username,
            ip_address=get_client_ip(request),
            user_agent=get_user_agent(request),
            reason="Account inactive",
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Inactive user account.",
        )

    access_token_expires = timedelta(minutes=security.ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = security.create_access_token(
        data={"sub": user_db.username}, expires_delta=access_token_expires
    )

    refresh_token_expires = timedelta(minutes=security.REFRESH_TOKEN_EXPIRE_MINUTES)
    refresh_token = security.create_refresh_token(
        data={"sub": user_db.username}, expires_delta=refresh_token_expires
    )

    token_data = schemas.Token(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
    )

    await check_and_grant_retroactive_achievements(db, user_db.id)
    await db.commit()
    await db.refresh(user_db)

    user_data = schemas.User.model_validate(user_db)

    audit_logger.login_success(
        user_id=user_db.id,
        username=user_db.username,
        ip_address=get_client_ip(request),
        user_agent=get_user_agent(request),
    )

    return schemas.LoginResponse(token=token_data, user=user_data)


@auth_root_router.post("/refresh", response_model=schemas.Token)
@limiter.limit(get_refresh_limit_value)
async def refresh_access_token(
    request: Request,
    refresh_request: schemas.RefreshTokenRequest,
    db: AsyncSession = Depends(get_db),
):
    try:
        payload = security.jwt.decode(
            refresh_request.refresh_token,
            security.SECRET_KEY,
            algorithms=[security.ALGORITHM],
        )
        if payload.get("type") != "refresh":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token type",
                headers={"WWW-Authenticate": "Bearer"},
            )
        username: str = payload.get("sub")
        if username is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token payload",
                headers={"WWW-Authenticate": "Bearer"},
            )
    except security.JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user_db = await crud.get_user_by_username(db, username=username)
    if not user_db or not user_db.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive",
            headers={"WWW-Authenticate": "Bearer"},
        )

    access_token_expires = timedelta(minutes=security.ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = security.create_access_token(
        data={"sub": user_db.username}, expires_delta=access_token_expires
    )

    refresh_token_expires = timedelta(minutes=security.REFRESH_TOKEN_EXPIRE_MINUTES)
    new_refresh_token = security.create_refresh_token(
        data={"sub": user_db.username}, expires_delta=refresh_token_expires
    )

    return schemas.Token(
        access_token=access_token, refresh_token=new_refresh_token, token_type="bearer"
    )


@auth_root_router.post(
    "/register",
    response_model=schemas.ApiResponse,
    status_code=status.HTTP_200_OK,
    summary="Register new user",
)
@limiter.limit(get_register_limit_value)  # Protection against mass bot registration
async def register_user(
    user: schemas.UserCreate, request: Request, db: AsyncSession = Depends(get_db)
):
    """
    Registers a new user, sends a confirmation email, and waits for activation.
    """
    logger.info(
        f"REGISTRATION REQUEST: username={user.username}, email={user.email}, source={user.source}"
    )

    # The requested plan is a REQUEST, never a grant. It is validated here so
    # an unknown value is a clear 400 instead of a silent downgrade, and the
    # actual entitlement is decided in crud.create_user: a new account starts
    # on the registration trial tier (when a trial is really running) or on
    # `free`. A paid tier is never granted at signup.
    if user.plan:
        requested_plan = user.plan.strip().lower()
        if requested_plan not in plans_config.get_all_plans():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Unknown plan requested.",
            )
        user.plan = requested_plan

    db_user = await crud.get_user_by_username(db, username=user.username)
    if db_user:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Username already registered",
        )

    db_user_by_email = await crud.get_user_by_email(db, email=user.email)
    if db_user_by_email:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email already registered",
        )

    # Referral logic
    referred_by_user_id = None
    if user.ref_code:
        referrer = await crud.get_user_by_referral_code(db, referral_code=user.ref_code)
        if referrer:
            referred_by_user_id = referrer.id
        else:
            logger.warning(
                f"Referral code '{user.ref_code}' provided but no user found."
            )

    # If email confirmation is disabled, create an active user right away
    if not security.EMAIL_CONFIRMATION_ENABLED:
        new_user = await crud.create_user(
            db=db, user=user, referred_by_user_id=referred_by_user_id, is_active=True
        )
        if referred_by_user_id:
            await crud.create_pending_bonuses_for_referral(
                db, referrer_id=referred_by_user_id, referred_id=new_user.id
            )
        await db.commit()
        # Best-effort welcome email (non-blocking)
        _send_welcome_email(new_user)
        # Best-effort onboarding sequence scheduling (non-blocking)
        _schedule_onboarding_sequence(new_user.id)
        return {
            "data": {
                "message": "Registration successful. You can now log in.",
                "requires_confirmation": False,
            }
        }

    new_user = await crud.create_user(
        db=db, user=user, referred_by_user_id=referred_by_user_id
    )

    if referred_by_user_id:
        await crud.create_pending_bonuses_for_referral(
            db, referrer_id=referred_by_user_id, referred_id=new_user.id
        )

    await db.commit()
    await db.refresh(new_user)

    # --- Email Confirmation Logic ---
    token = security.email_confirmation_serializer.dumps(
        new_user.email, salt=security.EMAIL_CONFIRMATION_SALT
    )

    frontend_url = os.getenv("FRONTEND_BASE_URL", "http://localhost:5173")
    # Use PWA path if registration came from PWA
    if user.source == "pwa":
        confirm_url = f"{frontend_url}/pwa/confirm-email/{token}"
    else:
        confirm_url = f"{frontend_url}/confirm-email/{token}"

    # Send email
    from ..email_utils import send_email

    subject = "Confirm your email for DepthSight"
    html_content = f"""<html>
<body>
<h2>Welcome to DepthSight!</h2>
<p>Please click the link below to confirm your email address:</p>
<p><a href="{confirm_url}">Confirm Email</a></p>
<p>If you did not register for an account, please ignore this email.</p>
</body>
</html>"""
    try:
        send_email(new_user.email, subject, html_content)
    except Exception as e:
        logger.error(
            f"Failed to send confirmation email to {new_user.email}: {e}", exc_info=True
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The email service is currently unavailable. Please try again later.",
        )

    logger.info(f"CONFIRMATION URL FOR {new_user.email}: {confirm_url}")

    return {
        "data": {
            "message": "Registration successful. Please check your email to confirm your account.",
            "requires_confirmation": True,
        }
    }


@auth_router.get("/confirm-email/{token}", response_model=schemas.LoginResponse)
async def confirm_email(token: str, db: AsyncSession = Depends(get_db)):
    try:
        email = security.email_confirmation_serializer.loads(
            token,
            salt=security.EMAIL_CONFIRMATION_SALT,
            max_age=86400,  # 24 hours for confirmation
        )
        logger.info(f"Email confirmation token decoded successfully for: {email}")
    except Exception as e:
        logger.error(f"Email confirmation failed: Invalid or expired token. Error: {e}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The confirmation link is invalid or has expired. Please request a new confirmation email.",
        )

    user = await crud.get_user_by_email(db, email=email)

    if not user:
        logger.error(
            f"Email confirmation failed: User with email {email} not found in database"
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"User with email {email} not found.",
        )

    if user.is_active:
        logger.info(f"User {email} is already active, proceeding with login")
    else:
        logger.info(f"Activating user account for: {email}")
        user.is_active = True
        await db.commit()
        await db.refresh(user)
        logger.info(f"User account activated successfully for: {email}")
        # Welcome email only on the activation transition (not on every
        # resend / re-click of the confirmation link).
        _send_welcome_email(user)
        # Onboarding sequence scheduled only on the activation transition.
        _schedule_onboarding_sequence(user.id)

    # Create token and return complete login response
    access_token_expires = timedelta(minutes=security.ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = security.create_access_token(
        data={"sub": user.username}, expires_delta=access_token_expires
    )
    token_data = schemas.Token(access_token=access_token, token_type="bearer")
    user_data = schemas.User.model_validate(user)

    logger.info(f"Email confirmation completed successfully for: {email}")
    return schemas.LoginResponse(token=token_data, user=user_data)


@auth_router.post("/resend-confirmation", response_model=schemas.ApiResponse)
async def resend_confirmation_email(
    email_request: schemas.EmailRequest, db: AsyncSession = Depends(get_db)
):
    """
    Resends email confirmation letter for inactive users.
    """
    user = await crud.get_user_by_email(db, email=email_request.email)

    if not user:
        # Do not disclose email existence in the system
        logger.warning(
            f"Resend confirmation requested for non-existent email: {email_request.email}"
        )
        return {
            "data": {
                "message": "If this email is registered, a confirmation link has been sent."
            }
        }

    if user.is_active:
        logger.info(
            f"Resend confirmation requested for already active user: {email_request.email}"
        )
        return {
            "data": {"message": "This account is already activated. You can log in."}
        }

    # Generate a new token
    token = security.email_confirmation_serializer.dumps(
        user.email, salt=security.EMAIL_CONFIRMATION_SALT
    )

    frontend_url = os.getenv("FRONTEND_BASE_URL", "http://localhost:5173")
    confirm_url = f"{frontend_url}/confirm-email/{token}"

    # Send email
    from .email_utils import send_email

    subject = "Confirm your email for DepthSight"
    html_content = f"""<html>
<body>
<h2>Welcome to DepthSight!</h2>
<p>Please click the link below to confirm your email address:</p>
<p><a href="{confirm_url}">Confirm Email</a></p>
<p>This link will expire in 24 hours.</p>
<p>If you did not register for an account, please ignore this email.</p>
</body>
</html>"""

    try:
        send_email(user.email, subject, html_content)
        logger.info(f"Confirmation email resent to: {user.email}")
    except Exception as e:
        logger.error(
            f"Failed to resend confirmation email to {user.email}: {e}", exc_info=True
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The email service is currently unavailable. Please try again later.",
        )

    return {
        "data": {
            "message": "If this email is registered, a confirmation link has been sent."
        }
    }


@auth_router.post("/forgot-password", response_model=schemas.ApiResponse)
async def forgot_password(
    request: schemas.PasswordResetRequest, db: AsyncSession = Depends(get_db)
):
    """
    Initiates password recovery process.
    Sends reset link email if email is registered.
    """
    user = await crud.get_user_by_email(db, email=request.email)

    # Always return the same response for security
    success_msg = {
        "data": {
            "message": "If this email is registered, a password reset link has been sent."
        }
    }

    if not user:
        logger.warning(
            f"Password reset requested for non-existent email: {request.email}"
        )
        return success_msg

    # Generate password reset token
    token = security.password_reset_serializer.dumps(
        user.email, salt=security.PASSWORD_RESET_SALT
    )

    frontend_url = os.getenv("FRONTEND_BASE_URL", "http://localhost:5173")
    if request.source == "pwa":
        reset_url = f"{frontend_url}/pwa/reset-password/{token}"
    else:
        reset_url = f"{frontend_url}/reset-password/{token}"

    # Send email
    from ..email_utils import send_email

    subject = "Reset your password for DepthSight"
    html_content = f"""<html>
<body>
<h2>Password Reset Request</h2>
<p>We received a request to reset your password. Click the link below to set a new password:</p>
<p><a href="{reset_url}">Reset Password</a></p>
<p>This link will expire in 1 hour.</p>
<p>If you did not request a password reset, please ignore this email.</p>
</body>
</html>"""

    try:
        send_email(user.email, subject, html_content)
        logger.info(f"Password reset email sent to: {user.email}")
    except Exception as e:
        logger.error(
            f"Failed to send password reset email to {user.email}: {e}", exc_info=True
        )
        # In this case, an error can be returned as it is a technical failure
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The email service is currently unavailable. Please try again later.",
        )

    return success_msg


@auth_router.post("/reset-password", response_model=schemas.ApiResponse)
async def reset_password(
    request: schemas.PasswordResetConfirm, db: AsyncSession = Depends(get_db)
):
    """
    Resets user password using a valid token.
    """
    try:
        email = security.password_reset_serializer.loads(
            request.token,
            salt=security.PASSWORD_RESET_SALT,
            max_age=security.PASSWORD_RESET_TOKEN_MAX_AGE,
        )
    except Exception as e:
        logger.error(f"Password reset failed: Invalid or expired token. Error: {e}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The password reset link is invalid or has expired.",
        )

    user = await crud.get_user_by_email(db, email=email)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found.",
        )

    # Hash and update password
    user.hashed_password = security.get_password_hash(request.new_password)
    await db.commit()

    logger.info(f"Password reset successfully for user: {email}")
    return {
        "data": {
            "message": "Your password has been reset successfully. You can now log in."
        }
    }
