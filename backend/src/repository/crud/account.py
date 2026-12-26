import datetime
import typing

import sqlalchemy
from sqlalchemy.sql import functions as sqlalchemy_functions

from src.models.db.account import Account
from src.models.enums.role import Role
from src.models.schemas.account import AccountAdminCreate, AccountInCreate, AccountInLogin, AccountInUpdate
from src.repository.crud.base import BaseCRUDRepository
from src.securities.hashing.password import pwd_generator
from src.securities.verifications.credentials import credential_verifier
from src.utilities.exceptions.database import EntityAlreadyExists, EntityDoesNotExist
from src.utilities.exceptions.password import PasswordDoesNotMatch


class AccountCRUDRepository(BaseCRUDRepository):
    async def create_account(self, account_create: AccountInCreate) -> Account:
        new_account = Account(username=account_create.username, email=account_create.email, is_logged_in=True)

        new_account.set_hash_salt(hash_salt=pwd_generator.generate_salt)
        new_account.set_hashed_password(
            hashed_password=pwd_generator.generate_hashed_password(
                hash_salt=new_account.hash_salt, new_password=account_create.password
            )
        )

        self.async_session.add(instance=new_account)
        await self.async_session.commit()
        await self.async_session.refresh(instance=new_account)

        return new_account

    async def create_admin_account(self, account_create: AccountAdminCreate) -> Account:
        new_account = Account(
            username=account_create.username,
            email=account_create.email,
            role=account_create.role.value,
            is_active=account_create.is_active,
            is_verified=account_create.is_verified,
            is_logged_in=False,
        )

        new_account.set_hash_salt(hash_salt=pwd_generator.generate_salt)
        new_account.set_hashed_password(
            hashed_password=pwd_generator.generate_hashed_password(
                hash_salt=new_account.hash_salt,
                new_password=account_create.password,
            )
        )

        self.async_session.add(instance=new_account)
        await self.async_session.commit()
        await self.async_session.refresh(instance=new_account)

        return new_account

    async def read_accounts(self) -> typing.Sequence[Account]:
        stmt = sqlalchemy.select(Account)
        query = await self.async_session.execute(statement=stmt)
        return query.scalars().all()

    async def read_accounts_by_roles(self, roles: typing.Iterable[str]) -> typing.Sequence[Account]:
        stmt = sqlalchemy.select(Account).where(Account.role.in_(list(roles))).order_by(Account.id)
        query = await self.async_session.execute(statement=stmt)
        return query.scalars().all()

    async def read_account_by_id(self, id: int) -> Account:
        stmt = sqlalchemy.select(Account).where(Account.id == id)
        query = await self.async_session.execute(statement=stmt)
        account = query.scalar_one_or_none()

        if not account:
            raise EntityDoesNotExist(f"Account with id `{id}` does not exist!")

        return account  # type: ignore

    async def read_account_by_username(self, username: str) -> Account:
        stmt = sqlalchemy.select(Account).where(Account.username == username)
        query = await self.async_session.execute(statement=stmt)

        if not query:
            raise EntityDoesNotExist(f"Account with username `{username}` does not exist!")

        return query.scalar()  # type: ignore

    async def read_account_by_email(self, email: str) -> Account:
        stmt = sqlalchemy.select(Account).where(Account.email == email)
        query = await self.async_session.execute(statement=stmt)

        if not query:
            raise EntityDoesNotExist(f"Account with email `{email}` does not exist!")

        return query.scalar()  # type: ignore

    async def read_user_by_password_authentication(self, account_login: AccountInLogin) -> Account:
        stmt = sqlalchemy.select(Account).where(Account.email == account_login.email)
        query = await self.async_session.execute(statement=stmt)
        db_account = query.scalar()

        if not db_account:
            raise EntityDoesNotExist(f"Wrong email! User asked {account_login.email}!")

        if not db_account.is_active:
            raise EntityDoesNotExist(f"Account with email `{account_login.email}` is inactive!")

        if not pwd_generator.is_password_authenticated(hash_salt=db_account.hash_salt, password=account_login.password, hashed_password=db_account.hashed_password):  # type: ignore
            raise PasswordDoesNotMatch("Password does not match!")

        return db_account  # type: ignore

    async def update_account_by_id(self, id: int, account_update: AccountInUpdate) -> Account:
        new_account_data = account_update.model_dump()

        select_stmt = sqlalchemy.select(Account).where(Account.id == id)
        query = await self.async_session.execute(statement=select_stmt)
        update_account = query.scalar()

        if not update_account:
            raise EntityDoesNotExist(f"Account with id `{id}` does not exist!")  # type: ignore

        update_stmt = sqlalchemy.update(table=Account).where(Account.id == update_account.id).values(updated_at=sqlalchemy_functions.now())  # type: ignore

        if new_account_data["username"]:
            update_stmt = update_stmt.values(username=new_account_data["username"])

        if new_account_data["email"]:
            update_stmt = update_stmt.values(email=new_account_data["email"])

        if new_account_data["password"]:
            update_account.set_hash_salt(hash_salt=pwd_generator.generate_salt)  # type: ignore
            update_account.set_hashed_password(hashed_password=pwd_generator.generate_hashed_password(hash_salt=update_account.hash_salt, new_password=new_account_data["password"]))  # type: ignore

        if "role" in new_account_data and new_account_data["role"]:
            role = new_account_data["role"]
            update_stmt = update_stmt.values(role=role.value if isinstance(role, Role) else role)

        if "is_active" in new_account_data and new_account_data["is_active"] is not None:
            update_stmt = update_stmt.values(is_active=new_account_data["is_active"])

        if "is_verified" in new_account_data and new_account_data["is_verified"] is not None:
            update_stmt = update_stmt.values(is_verified=new_account_data["is_verified"])

        await self.async_session.execute(statement=update_stmt)
        await self.async_session.commit()
        await self.async_session.refresh(instance=update_account)

        return update_account  # type: ignore

    async def delete_account_by_id(self, id: int) -> str:
        select_stmt = sqlalchemy.select(Account).where(Account.id == id)
        query = await self.async_session.execute(statement=select_stmt)
        delete_account = query.scalar()

        if not delete_account:
            raise EntityDoesNotExist(f"Account with id `{id}` does not exist!")  # type: ignore

        stmt = (
            sqlalchemy.update(table=Account)
            .where(Account.id == delete_account.id)
            .values(is_active=False, is_logged_in=False, updated_at=sqlalchemy_functions.now())
        )

        await self.async_session.execute(statement=stmt)
        await self.async_session.commit()

        return f"Account with id '{id}' is successfully deactivated!"

    async def is_username_taken(self, username: str, exclude_account_id: int | None = None) -> bool:
        username_stmt = sqlalchemy.select(Account.username).select_from(Account).where(Account.username == username)
        if exclude_account_id is not None:
            username_stmt = username_stmt.where(Account.id != exclude_account_id)
        username_query = await self.async_session.execute(username_stmt)
        db_username = username_query.scalar()

        if not credential_verifier.is_username_available(username=db_username):
            raise EntityAlreadyExists(f"The username `{username}` is already taken!")  # type: ignore

        return True

    async def is_email_taken(self, email: str, exclude_account_id: int | None = None) -> bool:
        email_stmt = sqlalchemy.select(Account.email).select_from(Account).where(Account.email == email)
        if exclude_account_id is not None:
            email_stmt = email_stmt.where(Account.id != exclude_account_id)
        email_query = await self.async_session.execute(email_stmt)
        db_email = email_query.scalar()

        if not credential_verifier.is_email_available(email=db_email):
            raise EntityAlreadyExists(f"The email `{email}` is already registered!")  # type: ignore

        return True

    async def update_account_role(self, account_id: int, role: str) -> Account:
        stmt = sqlalchemy.select(Account).where(Account.id == account_id)
        query = await self.async_session.execute(statement=stmt)
        account = query.scalar()

        if not account:
            raise EntityDoesNotExist(f"Account with id `{account_id}` does not exist!")

        account.role = role
        await self.async_session.commit()
        await self.async_session.refresh(instance=account)

        return account  # type: ignore

    async def set_subscription_terms_permission(self, account_id: int, value: bool) -> Account:
        account = await self.read_account_by_id(id=account_id)
        account.can_manage_subscription_terms = value
        await self.async_session.commit()
        await self.async_session.refresh(instance=account)
        return account

    async def set_verification_code(self, account: Account, code: str) -> None:
        hashed_code = pwd_generator.generate_hashed_password(
            hash_salt=account.hash_salt, new_password=code  # type: ignore
        )
        account.set_verification_code(code=hashed_code)
        account.verification_code_expires_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
            minutes=10
        )
        await self.async_session.commit()
        await self.async_session.refresh(instance=account)

    async def verify_account_code(self, email: str, code: str) -> Account:
        stmt = sqlalchemy.select(Account).where(Account.email == email)
        query = await self.async_session.execute(statement=stmt)
        db_account = query.scalar()

        if not db_account:
            raise EntityDoesNotExist(f"Account with email `{email}` does not exist!")

        code_expired = (
            db_account.verification_code_expires_at is None
            or datetime.datetime.now(datetime.timezone.utc) > db_account.verification_code_expires_at.replace(
                tzinfo=datetime.timezone.utc
            )
        )
        code_invalid = db_account.verification_code is None or not pwd_generator.is_password_authenticated(
            hash_salt=db_account.hash_salt,  # type: ignore
            password=code,
            hashed_password=db_account.verification_code,
        )
        if code_invalid or code_expired:
            raise ValueError("Invalid or expired verification code.")

        db_account.is_verified = True
        db_account.set_verification_code(code=None)
        db_account.verification_code_expires_at = None
        await self.async_session.commit()
        await self.async_session.refresh(instance=db_account)

        return db_account  # type: ignore
