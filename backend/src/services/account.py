import secrets

import fastapi

from src.models.db.account import Account
from src.models.enums.role import Role
from src.models.schemas.account import (
    AcademyManagerOut,
    AccountAdminCreate,
    AccountAdminUpdate,
    AccountInCreate,
    AccountInLogin,
    AccountInResponse,
    AccountInUpdate,
    AccountPermissions,
    AccountRoleUpdate,
    AccountVerifyCode,
    AccountWithToken,
)
from src.repository.crud.account import AccountCRUDRepository
from src.securities.authorizations.jwt import jwt_generator
from src.utilities.email.smtp import send_verification_email as smtp_send_verification_email

ACADEMY_MANAGER_ROLES = (Role.FOOTBALL_MANAGER.value, Role.BOXING_MANAGER.value)


def _permissions(account: Account) -> AccountPermissions:
    return AccountPermissions(can_manage_subscription_terms=bool(account.can_manage_subscription_terms))


class AccountService:
    def __init__(self, account_repo: AccountCRUDRepository) -> None:
        self.account_repo = account_repo

    def _build_response(self, account: Account) -> AccountInResponse:
        token = jwt_generator.generate_access_token(account=account)
        return AccountInResponse(
            id=account.id,
            authorized_account=AccountWithToken(
                token=token,
                username=account.username,
                email=account.email,  # type: ignore
                role=account.role,
                is_verified=account.is_verified,
                is_active=account.is_active,
                is_logged_in=account.is_logged_in,
                created_at=account.created_at,
                updated_at=account.updated_at,
                permissions=_permissions(account),
            ),
        )

    def build_me(self, account: Account) -> AccountWithToken:
        return self._build_response(account=account).authorized_account

    async def signup(self, account_create: AccountInCreate) -> AccountInResponse:
        await self.account_repo.is_username_taken(username=account_create.username)
        await self.account_repo.is_email_taken(email=account_create.email)
        new_account = await self.account_repo.create_account(account_create=account_create)
        await self.send_verification_email(email=account_create.email)
        return self._build_response(account=new_account)

    async def create_account(self, account_create: AccountAdminCreate) -> AccountInResponse:
        await self.account_repo.is_username_taken(username=account_create.username)
        await self.account_repo.is_email_taken(email=account_create.email)
        new_account = await self.account_repo.create_admin_account(account_create=account_create)
        return self._build_response(account=new_account)

    async def send_verification_email(self, email: str) -> dict[str, str]:
        code = str(secrets.randbelow(900000) + 100000)
        db_account = await self.account_repo.read_account_by_email(email=email)
        await self.account_repo.set_verification_code(account=db_account, code=code)
        await smtp_send_verification_email(recipient_email=email, code=code)
        return {"message": f"Код подтверждения отправлен на {email}"}

    async def verify_code(self, payload: AccountVerifyCode) -> dict[str, str]:
        await self.account_repo.verify_account_code(email=payload.email, code=payload.code)
        return {"message": "Аккаунт успешно подтверждён!"}

    async def signin(self, account_login: AccountInLogin) -> AccountInResponse:
        db_account = await self.account_repo.read_user_by_password_authentication(account_login=account_login)
        return self._build_response(account=db_account)

    async def get_accounts(self) -> list[AccountInResponse]:
        db_accounts = await self.account_repo.read_accounts()
        return [self._build_response(account=account) for account in db_accounts]

    async def get_account_by_id(self, id: int) -> AccountInResponse:
        db_account = await self.account_repo.read_account_by_id(id=id)
        return self._build_response(account=db_account)

    async def update_account(self, id: int, account_update: AccountInUpdate) -> AccountInResponse:
        if account_update.username:
            await self.account_repo.is_username_taken(
                username=account_update.username,
                exclude_account_id=id,
            )
        if account_update.email:
            await self.account_repo.is_email_taken(
                email=str(account_update.email),
                exclude_account_id=id,
            )
        updated_account = await self.account_repo.update_account_by_id(id=id, account_update=account_update)
        return self._build_response(account=updated_account)

    async def update_staff_account(self, id: int, account_update: AccountAdminUpdate) -> AccountInResponse:
        return await self.update_account(id=id, account_update=account_update)

    async def delete_account(self, id: int) -> dict[str, str]:
        result = await self.account_repo.delete_account_by_id(id=id)
        return {"notification": result}

    async def list_academy_managers(self) -> list[AcademyManagerOut]:
        accounts = await self.account_repo.read_accounts_by_roles(ACADEMY_MANAGER_ROLES)
        return [
            AcademyManagerOut(id=a.id, username=a.username, email=a.email, role=a.role, permissions=_permissions(a))
            for a in accounts
        ]

    async def set_permissions(self, id: int, permissions: AccountPermissions) -> AcademyManagerOut:
        account = await self.account_repo.read_account_by_id(id=id)
        if account.role not in ACADEMY_MANAGER_ROLES:
            raise fastapi.HTTPException(
                status_code=fastapi.status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Subscription-terms permission applies only to football and boxing managers.",
            )
        updated = await self.account_repo.set_subscription_terms_permission(
            account_id=id, value=permissions.can_manage_subscription_terms
        )
        # No _build_response: that mints a JWT for the target account, which the admin must never receive.
        return AcademyManagerOut(
            id=updated.id,
            username=updated.username,
            email=updated.email,
            role=updated.role,
            permissions=_permissions(updated),
        )

    async def assign_role(self, payload: AccountRoleUpdate) -> AccountInResponse:
        updated = await self.account_repo.update_account_role(account_id=payload.account_id, role=payload.role)
        return self._build_response(account=updated)
