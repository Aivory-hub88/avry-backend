"""
Authentication API endpoints.
"""

import logging
from fastapi import APIRouter, BackgroundTasks, HTTPException, Header, Depends, Request
from typing import Optional

from app.models.user import (
    UserCreate, UserLogin, UserResponse, 
    EmailCode, ForgotPassword, PasswordReset, TokenPair, TokenRefreshRequest, AuthResponse
)
from app.services.auth_service import AuthService, PaymentRequiredError
from app.services import email_verification_service, password_reset_service, turnstile, welcome_email
from app.database.db_service import DatabaseService
from app.utils.cache import cache_user, get_cached_user

# Import event system (Phase 2)
try:
    from app.events import publisher as event_publisher
except Exception as e:
    event_publisher = None
    print(f"[!] Warning: Could not import event publisher: {e}")

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Create router
router = APIRouter(prefix="/api/v1/auth", tags=["authentication"])

# Initialize services
db_service = DatabaseService()
auth_service = AuthService(db_service)


def get_token_from_header(authorization: Optional[str] = Header(None)) -> Optional[str]:
    """Extract token from Authorization header"""
    if not authorization:
        return None
    
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    
    return parts[1]


@router.post("/register", response_model=AuthResponse)
async def register(
    user_data: UserCreate,
    request: Request,
    x_internal_token: Optional[str] = Header(None),
    background: BackgroundTasks = None,
):
    """
    Register new user account.

    Creates user with hashed password, generates JWT tokens,
    and creates session. Public calls must carry a Turnstile token
    (see app.services.turnstile).

    Args:
        user_data: UserCreate with email, password, company_name, turnstile_token

    Returns:
        AuthResponse with user info and token pair
    """
    # Behind Cloudflare + Traefik the client address is only in the headers;
    # it is advisory for Cloudflare, not a trust boundary.
    remote_ip = (
        request.headers.get("cf-connecting-ip")
        or (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        or None
    )
    try:
        await turnstile.verify_signup(
            user_data.turnstile_token,
            remote_ip=remote_ip,
            x_internal_token=x_internal_token,
        )
    except turnstile.TurnstileUnavailable:
        raise HTTPException(status_code=503, detail="Sign-up is temporarily unavailable")
    except turnstile.TurnstileRejected as e:
        logger.warning(f"Registration blocked by Turnstile ({e}) for {user_data.email}")
        raise HTTPException(status_code=403, detail="Human verification failed. Please try again")

    try:
        logger.info(f"Registration attempt for email: {user_data.email}")
        
        result = await auth_service.register(user_data)
        
        # Publish user.created event (Phase 2)
        if event_publisher:
            try:
                event_publisher.publish_user_created(
                    user_id=str(result.user.user_id),
                    email=result.user.email,
                    username=result.user.email.split("@")[0]
                )
                logger.info(f"[✓] Published user.created event for {result.user.user_id}")
            except Exception as e:
                logger.warning(f"[!] Failed to publish user.created event: {e}")
        
        logger.info(f"User registered successfully: {result.user.user_id}")
        # Someone signing up inside the Mail checkout is welcomed once, when
        # their mailbox is created.
        from_mail_checkout = (request.headers.get("origin") or "").startswith("https://mail.aivory.")
        if background is not None and not from_mail_checkout:
            background.add_task(welcome_email.send_account_welcome, result.user.email)
        return result
        
    except ValueError as e:
        logger.warning(f"Registration failed: {e}")
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Registration error: {e}")
        raise HTTPException(status_code=500, detail="Registration failed")


@router.post("/login", response_model=AuthResponse)
async def login(credentials: UserLogin, request: Request):
    """
    Login with email and password.
    
    Validates credentials, generates JWT tokens, and creates session.
    
    Args:
        credentials: UserLogin with email and password
        request: FastAPI Request object for getting client IP
        
    Returns:
        AuthResponse with user info and token pair
    """
    try:
        logger.info(f"Login attempt for email: {credentials.email}")
        
        result = await auth_service.login(credentials)
        
        # Publish auth.login event (Phase 2)
        if event_publisher:
            try:
                client_ip = request.client.host if request.client else "unknown"
                event_publisher.publish_auth_login(
                    user_id=str(result.user.user_id),
                    ip_address=client_ip
                )
                logger.info(f"[✓] Published auth.login event for {result.user.user_id}")
            except Exception as e:
                logger.warning(f"[!] Failed to publish auth.login event: {e}")
        
        logger.info(f"User logged in successfully: {result.user.user_id}")
        return result

    except PaymentRequiredError as e:
        logger.info(f"Login blocked (payment required) for {credentials.email}, deadline {e.deadline_at.isoformat()}")
        raise HTTPException(
            status_code=402,
            detail={"error": "payment_required", "deadline_at": e.deadline_at.isoformat()},
        )

    except ValueError as e:
        # Publish login failure event
        if event_publisher:
            try:
                client_ip = request.client.host if request.client else "unknown"
                event_publisher.publish_auth_failed(
                    email=credentials.email,
                    reason="invalid_credentials",
                    ip_address=client_ip
                )
                logger.info(f"[✓] Published auth.failed event for {credentials.email}")
            except Exception as e:
                logger.warning(f"[!] Failed to publish auth.failed event: {e}")
        
        logger.warning(f"Login failed: {e}")
        raise HTTPException(status_code=401, detail=str(e))
    except Exception as e:
        logger.error(f"Login error: {e}")
        raise HTTPException(status_code=500, detail="Login failed")


@router.post("/refresh", response_model=TokenPair)
async def refresh_token(request: TokenRefreshRequest):
    """
    Refresh access token using refresh token.
    
    Validates refresh token and session, generates new access token.
    
    Args:
        request: TokenRefreshRequest with refresh_token
        
    Returns:
        TokenPair with new access token and same refresh token
    """
    try:
        result = await auth_service.refresh_access_token(request.refresh_token)
        
        logger.info("Access token refreshed successfully")
        return result
        
    except ValueError as e:
        logger.warning(f"Token refresh failed: {e}")
        raise HTTPException(status_code=401, detail=str(e))
    except Exception as e:
        logger.error(f"Token refresh error: {e}")
        raise HTTPException(status_code=500, detail="Token refresh failed")


@router.post("/logout")
async def logout(request: TokenRefreshRequest):
    """
    Logout user by invalidating session.
    
    Deletes session from database, invalidating refresh token.
    
    Args:
        request: TokenRefreshRequest with refresh_token
        
    Returns:
        Success message
    """
    try:
        success = await auth_service.logout(request.refresh_token)
        
        # Publish auth.logout event (Phase 2)
        if success and event_publisher:
            try:
                # Try to extract user_id from refresh token if possible
                user_info = await auth_service.get_user_from_refresh_token(request.refresh_token)
                if user_info:
                    event_publisher.publish_auth_logout(user_id=str(user_info.get("user_id", "unknown")))
                    logger.info(f"[✓] Published auth.logout event")
            except Exception as e:
                logger.warning(f"[!] Failed to publish auth.logout event: {e}")
        
        if success:
            logger.info("User logged out successfully")
            return {"success": True, "message": "Logged out successfully"}
        else:
            raise HTTPException(status_code=400, detail="Logout failed")
        
    except Exception as e:
        logger.error(f"Logout error: {e}")
        raise HTTPException(status_code=500, detail="Logout failed")


@router.get("/me", response_model=UserResponse)
async def get_current_user(authorization: Optional[str] = Header(None)):
    """
    Get current user info from access token.
    
    Validates access token and returns user information.
    
    Args:
        authorization: Bearer token in Authorization header
        
    Returns:
        UserResponse with user info
    """
    try:
        token = get_token_from_header(authorization)
        if not token:
            raise HTTPException(status_code=401, detail="No authorization token provided")
        
        user = await auth_service.get_current_user(token)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid or expired token")
        
        return user
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get current user error: {e}")
        raise HTTPException(status_code=500, detail="Failed to get user info")


async def _signed_in_user_id(authorization: Optional[str]) -> str:
    token = get_token_from_header(authorization)
    user = await auth_service.get_current_user(token) if token else None
    if not user:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return user.user_id


@router.post("/email/code")
async def send_email_code(authorization: Optional[str] = Header(None)):
    """Mail a confirmation code to the signed-in account's own address."""
    user_id = await _signed_in_user_id(authorization)
    try:
        await email_verification_service.send_code(user_id)
    except email_verification_service.VerificationError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    return {"success": True}


@router.post("/email/verify")
async def verify_email(body: EmailCode, authorization: Optional[str] = Header(None)):
    """
    Confirm the signed-in account's address with the mailed code.

    Returns a new access token: one issued before the confirmation keeps
    reporting `email_verified: false`.
    """
    user_id = await _signed_in_user_id(authorization)
    try:
        user = await email_verification_service.verify(user_id, body.code)
    except email_verification_service.VerificationError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    return {"success": True, "access_token": auth_service.create_access_token(user)}


async def _mail_reset_link(email: str, audience: Optional[str], ip: Optional[str]) -> None:
    try:
        await password_reset_service.request_reset(email, audience, ip, limited=True)
    except Exception as e:
        logger.error(f"Password reset mail failed: {type(e).__name__}: {e}")


@router.post("/forgot-password")
async def forgot_password(body: ForgotPassword, request: Request, background: BackgroundTasks):
    """
    Mail a reset link. The answer is the same for every address, and is given
    before the lookup, so neither it nor its timing says who has an account.
    """
    ip = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else None)
    background.add_task(_mail_reset_link, body.email, body.audience, ip)
    return {"success": True, "message": "If that email is registered, a reset link is on its way."}


@router.get("/reset-password/check")
async def check_reset_link(token: str = ""):
    """Whether a link still works, without using it up."""
    row = await password_reset_service.peek(token)
    return {"valid": True, "email": row["email"]} if row else {"valid": False}


@router.post("/reset-password")
async def reset_password(body: PasswordReset):
    """Set a new password with a mailed link. Ends every session of the account."""
    ok, message = await password_reset_service.consume(body.token, body.new_password)
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"success": True, "message": message}


@router.post("/migrate-ids")
async def migrate_ids(
    diagnostic_id: Optional[str] = None,
    snapshot_id: Optional[str] = None,
    blueprint_id: Optional[str] = None,
    authorization: Optional[str] = Header(None)
):
    """
    Migrate localStorage IDs to user account.
    
    Links existing diagnostic/snapshot/blueprint records to user account.
    Called automatically after login/signup from frontend.
    
    Args:
        diagnostic_id: Diagnostic ID from localStorage
        snapshot_id: Snapshot ID from localStorage
        blueprint_id: Blueprint ID from localStorage
        authorization: Bearer token in Authorization header
        
    Returns:
        Migration status for each ID type
    """
    try:
        token = get_token_from_header(authorization)
        if not token:
            raise HTTPException(status_code=401, detail="No authorization token provided")
        
        user = await auth_service.get_current_user(token)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid or expired token")
        
        migrated = await auth_service.migrate_ids_to_user(
            user.user_id,
            diagnostic_id,
            snapshot_id,
            blueprint_id
        )
        
        logger.info(f"IDs migrated for user {user.user_id}: {migrated}")
        
        return {
            "success": True,
            "migrated": migrated,
            "message": "IDs migrated successfully"
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"ID migration error: {e}")
        raise HTTPException(status_code=500, detail="ID migration failed")
