"""Rename resource types of the campus Switch block to the names in the technical design.

Revision ID: c1a5c0de0002
Revises: c1a5c0de0001
Create Date: 2026-12-22 20:00:00.000000

"""

import sqlalchemy as sa
from alembic import op
from orchestrator.core.migrations.helpers import insert_resource_type

revision = "c1a5c0de0002"
down_revision = "c1a5c0de0001"
branch_labels = None
depends_on = None

# old name, new name, description
RENAMES = [
    ("switch_name", "hostname", "Hostname of the switch"),
    ("ims_id", "netbox_device_id", "NetBox device id"),
    ("mgmt_ipam_id", "mgmt_ipv4_ipam_id", "NetBox id of the IPv4 management address"),
]

# Only the Switch block moves: other blocks use ims_id too
MOVE_BLOCK = """
    UPDATE product_block_resource_types SET resource_type_id = new.resource_type_id
    FROM resource_types old, resource_types new, product_blocks pb
    WHERE old.resource_type = :old AND new.resource_type = :new AND pb.name = 'Switch'
      AND product_block_resource_types.product_block_id = pb.product_block_id
      AND product_block_resource_types.resource_type_id = old.resource_type_id
"""
MOVE_VALUES = """
    UPDATE subscription_instance_values SET resource_type_id = new.resource_type_id
    FROM resource_types old, resource_types new, product_blocks pb, subscription_instances si
    WHERE old.resource_type = :old AND new.resource_type = :new AND pb.name = 'Switch'
      AND si.product_block_id = pb.product_block_id
      AND subscription_instance_values.subscription_instance_id = si.subscription_instance_id
      AND subscription_instance_values.resource_type_id = old.resource_type_id
"""
DELETE_UNUSED = """
    DELETE FROM resource_types rt WHERE rt.resource_type = :old
      AND NOT EXISTS (SELECT 1 FROM product_block_resource_types p WHERE p.resource_type_id = rt.resource_type_id)
      AND NOT EXISTS (SELECT 1 FROM subscription_instance_values v WHERE v.resource_type_id = rt.resource_type_id)
"""


def rename(old: str, new: str, description: str) -> None:
    conn = op.get_bind()
    insert_resource_type(conn, new, description)
    for statement in (MOVE_BLOCK, MOVE_VALUES):
        conn.execute(sa.text(statement), {"old": old, "new": new})
    conn.execute(sa.text(DELETE_UNUSED), {"old": old})


def upgrade() -> None:
    for old, new, description in RENAMES:
        rename(old, new, description)


def downgrade() -> None:
    for old, new, description in RENAMES:
        rename(new, old, description)
