# Changes Summary: Admin Group Moderation Commands

## Objective
Modify `/warn`, `/mute`, `/ban` commands in admin groups to work ONLY with administrators. Target identification via `@username` is ignored; only `#tag`, reply, or validated numeric ID are accepted.

## Files Modified

### 1. `handlers/moderation_commands.py`

#### A. `_resolve_target` function (lines 149-240)
**Purpose**: Resolve user target from command token. Added admin-group filtering:

- **Admin group detection**: Checks if chat is supergroup/group and sender is owner/co_owner
- **`@username` ignored in admin groups**: Returns `None` if token starts with `@` and in admin group
- **Numeric ID validation**: Only accepts numeric target if user_id exists in `admins` table
- **`#tag` support**: Uses `get_admin_by_display_tag` to resolve by display tag
- **Reply support**: Handled via `_split_target` with `reply_user_id` (existing behavior preserved)
- **Regular groups**: Old behavior maintained (accepts `@username`, `#tag`, numeric ID)

**Key changes**:
- Added admin group check at function start
- `@username` in admin groups → `None` (filtered out)
- Numeric ID → validated against `repo.get_admin_by_tg_id()` 
- `#tag` → resolved via `repo.get_admin_by_display_tag()`
- Added admin validation return values

#### B. Usage strings (lines 49-61)
Updated to reflect new admin-group format:
- `_USAGE_WARN`: `/warn #ник Причина` or `Reply + /warn Причина`
- `_USAGE_UNWARN`: `/unwarn #ник` or `Reply + /unwarn`
- `_USAGE_MUTE`: `/mute #ник 2ч Причина` or `Reply + мут 2ч Причина`
- `_USAGE_BAN`: `/ban #ник Причина` or `Reply +бан Причина`
- `_ERROR_TARGET`: Updated message to guide admin-group users

#### C. `_cmd_warn` handler (lines 339-390+)
Added admin validation after `_resolve_target`:
```python
admin_validator = await repo.get_admin_by_tg_id(get_conn(), target.user_id)
if not admin_validator:
    await message.answer("Эта команда работает только с администраторами")
    return
```

#### D. `_cmd_mute` handler (lines ~514-530)
Added same admin validation after target resolution.

#### E. `_cmd_ban` handler (lines ~540-560)
Added same admin validation after target resolution.

#### F. Fallback handler silencing (lines 713-717)
Updated to silently return for non-PRIVATE chats instead of sending "только в LS" error:
```python
if chat_type != ChatType.PRIVATE:
    return  # No more "только в LS" in groups
```

## Behavior Changes

### In Admin Groups:
- `/warn #support Reason` → Works (resolves by #tag)
- `/warn @user Reason` → Ignored/shows error (admin group only accepts #tag/reply)
- `/warn Reply` → Works (uses replied admin's user_id)
- `/mute #admin 2h Reason` → Works
- `/mute @user 2h Reason` → Ignored in admin groups
- `/ban #spammer Reason` → Works
- `/ban @user Reason` → Ignored in admin groups

### Validation:
- After target resolution, checks `admins` table
- If target user_id NOT in admins → `"Эта команда работает только с администраторами"`
- If target IS admin → Proceeds with action

### In Regular Groups:
- Old behavior preserved: `@username` still works
- `#tag` still works
- Numeric ID still works
- No admin validation filtering (as per requirement: "Не ломать логику для обычных групп")

## Test Results
- All 20 existing tests in `tests/test_moderation_commands.py` pass
- No regressions introduced