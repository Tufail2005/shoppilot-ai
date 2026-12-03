from app.repositories import profiles as profiles_repository


async def get_user_role(
    cursor,
    *,
    user_id: str,
) -> str | None:
    role = await profiles_repository.get_profile_role(
        cursor,
        user_id=user_id,
    )
    if role is None:
        return None
    # A verified JWT can outlive a ban or account deletion. Role-gated
    # mutations must not proceed for an inactive account.
    if not await profiles_repository.is_active_account(cursor, user_id=user_id):
        return None
    return role