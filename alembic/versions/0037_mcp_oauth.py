"""远程 MCP 的 OAuth 授权服务器：客户端 / 授权码 / 令牌 / 待确认授权

为什么需要一整套 OAuth 落库位
------------------------------
Gemini 的「Cloud MCP」接入表单只有 Server URL + OAuth Client ID/Secret，
**没有自定义请求头的地方**。原先 ``/mcp`` 只认 ``sk-`` API Key，这类客户端
填不进 ``Authorization: Bearer sk-...``，因此永远连不上。要连上就必须真实现
OAuth 2.1 授权码流程，而授权码流程需要四个以前不存在的落库位。

四张表各自的必要性
------------------
1. ``oauth_client``：MCP 客户端都会先打 ``/register`` 自助注册（RFC 7591），
   注册结果要持久化，否则进程重启后已接入的客户端全部失效。``redirect_uris``
   是防开放重定向的唯一依据，必须存下来并做精确匹配。
2. ``oauth_consent_request``：``/authorize`` **不能**直接签发授权码。动态注册
   是公开的，client_id 不是秘密；如果拿到 client_id 就能换令牌，OAuth 只是换了
   个名字的匿名访问。所以先暂存请求，等管理员在同意页上确认后再签发。
3. ``oauth_authorization_code``：一次性授权码（5 分钟）。``used_at`` 是重放
   防线——换过一次立即置位，重放直接拒。
4. ``oauth_token``：access / refresh 合成一张表，用 ``kind`` 区分。拆两张会让
   ``revoke_token`` 要改两处，漏一处就是「撤销了还能用」。

共同的安全姿态
--------------
**只存哈希**。令牌、授权码全部 sha256 落库，明文只在签发那一刻返回一次，
与 ``api_key`` 完全一致。拿到数据库也伪造不出令牌，也无法反推出别人的令牌。

令牌最终映射到 ``api_key.id``
-----------------------------
OAuth 不另立权限模型：它只是「另一种拿到那把 Key 的方式」。限流窗口
（``api_rate_window``）、审计（``api_call_log``）、scope 判断、远程写开关全部
原样复用，不存在第二条权限路径——两条路径的规则漂移过一次就很难再对齐。

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-04 10:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0037"
down_revision: Union[str, Sequence[str], None] = "0036"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "oauth_client",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("client_id", sa.String(length=64), nullable=False),
        sa.Column("client_secret_enc", sa.String(length=512), nullable=False, server_default=""),
        sa.Column("client_name", sa.String(length=120), nullable=False, server_default=""),
        sa.Column("redirect_uris", sa.JSON(), nullable=True),
        sa.Column("grant_types", sa.JSON(), nullable=True),
        sa.Column("scope", sa.String(length=512), nullable=False, server_default=""),
        sa.Column(
            "token_endpoint_auth_method",
            sa.String(length=32),
            nullable=False,
            server_default="client_secret_post",
        ),
        sa.Column("client_uri", sa.String(length=512), nullable=False, server_default=""),
        sa.Column("logo_uri", sa.String(length=512), nullable=False, server_default=""),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_oauth_client_client_id", "oauth_client", ["client_id"], unique=True)

    op.create_table(
        "oauth_authorization_code",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("code_hash", sa.String(length=128), nullable=False),
        sa.Column("client_id", sa.String(length=64), nullable=False),
        sa.Column("scopes", sa.JSON(), nullable=True),
        sa.Column("redirect_uri", sa.String(length=512), nullable=False, server_default=""),
        sa.Column(
            "redirect_uri_provided_explicitly",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.Column("code_challenge", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("resource", sa.String(length=512), nullable=False, server_default=""),
        sa.Column("api_key_id", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("used_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        # 删掉一把 Key 时，由它换出去的所有授权码与令牌一起失效。
        # 不留孤儿：``api_key_id`` 指向一个不存在的 Key 会让鉴权走进
        # 「Key 有效但找不到」的含混分支。
        sa.ForeignKeyConstraint(["api_key_id"], ["api_key.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_oauth_authorization_code_code_hash", "oauth_authorization_code", ["code_hash"], unique=True)
    op.create_index("ix_oauth_authorization_code_client_id", "oauth_authorization_code", ["client_id"])
    op.create_index("ix_oauth_authorization_code_api_key_id", "oauth_authorization_code", ["api_key_id"])
    op.create_index("ix_oauth_authorization_code_expires_at", "oauth_authorization_code", ["expires_at"])

    op.create_table(
        "oauth_token",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("token_hash", sa.String(length=128), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False, server_default="access"),
        sa.Column("client_id", sa.String(length=64), nullable=False),
        sa.Column("scopes", sa.JSON(), nullable=True),
        sa.Column("resource", sa.String(length=512), nullable=False, server_default=""),
        sa.Column("api_key_id", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["api_key_id"], ["api_key.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_oauth_token_token_hash", "oauth_token", ["token_hash"], unique=True)
    op.create_index("ix_oauth_token_client_id", "oauth_token", ["client_id"])
    op.create_index("ix_oauth_token_api_key_id", "oauth_token", ["api_key_id"])
    # 鉴权热路径每次请求都按 token_hash 查一遍，同时要判断没过期；
    # 后台清理按 expires_at 扫，两者都靠各自索引。
    op.create_index("ix_oauth_token_expires_at", "oauth_token", ["expires_at"])

    op.create_table(
        "oauth_consent_request",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("ticket", sa.String(length=64), nullable=False),
        sa.Column("client_id", sa.String(length=64), nullable=False),
        sa.Column("scopes", sa.JSON(), nullable=True),
        sa.Column("redirect_uri", sa.String(length=512), nullable=False, server_default=""),
        sa.Column(
            "redirect_uri_provided_explicitly",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.Column("code_challenge", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("state", sa.String(length=512), nullable=False, server_default=""),
        sa.Column("resource", sa.String(length=512), nullable=False, server_default=""),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("consumed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_oauth_consent_request_ticket", "oauth_consent_request", ["ticket"], unique=True)
    op.create_index("ix_oauth_consent_request_client_id", "oauth_consent_request", ["client_id"])
    op.create_index("ix_oauth_consent_request_expires_at", "oauth_consent_request", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_oauth_consent_request_expires_at", table_name="oauth_consent_request")
    op.drop_index("ix_oauth_consent_request_client_id", table_name="oauth_consent_request")
    op.drop_index("ix_oauth_consent_request_ticket", table_name="oauth_consent_request")
    op.drop_table("oauth_consent_request")

    op.drop_index("ix_oauth_token_expires_at", table_name="oauth_token")
    op.drop_index("ix_oauth_token_api_key_id", table_name="oauth_token")
    op.drop_index("ix_oauth_token_client_id", table_name="oauth_token")
    op.drop_index("ix_oauth_token_token_hash", table_name="oauth_token")
    op.drop_table("oauth_token")

    op.drop_index("ix_oauth_authorization_code_expires_at", table_name="oauth_authorization_code")
    op.drop_index("ix_oauth_authorization_code_api_key_id", table_name="oauth_authorization_code")
    op.drop_index("ix_oauth_authorization_code_client_id", table_name="oauth_authorization_code")
    op.drop_index("ix_oauth_authorization_code_code_hash", table_name="oauth_authorization_code")
    op.drop_table("oauth_authorization_code")

    op.drop_index("ix_oauth_client_client_id", table_name="oauth_client")
    op.drop_table("oauth_client")
