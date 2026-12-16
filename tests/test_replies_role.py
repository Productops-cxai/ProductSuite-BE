"""Collection Agent role: what it may hold, how it is seeded, and what it does not count as."""

from app.infrastructure.database.models import (
    PayflowPermissionModel,
    PayflowRoleModel,
    PayflowRolePermissionModel,
    PayflowUserMembershipModel,
)
from app.infrastructure.database.seeder import _PERMISSION_SEED
from app.modules.payflow.services.client_service import PayflowClientService
from app.shared.payflow_permissions import COLLECTION_AGENT_PERMISSIONS, REPLY_PERMISSIONS
from tests.replies_support import auth, make_user, reply_world, role_id, seed_roles  # noqa: F401


def _codes(db, role_code):
    return {
        code
        for (code,) in db.query(PayflowPermissionModel.code)
        .join(
            PayflowRolePermissionModel,
            PayflowRolePermissionModel.permission_id == PayflowPermissionModel.id,
        )
        .join(PayflowRoleModel, PayflowRoleModel.id == PayflowRolePermissionModel.payflow_role_id)
        .filter(PayflowRoleModel.code == role_code)
    }


def test_seed_creates_role_with_twelve_permissions(db_session):
    seed_roles(db_session)
    role = db_session.query(PayflowRoleModel).filter_by(code="collection_agent").one()
    assert (role.is_built_in, role.scope, role.name) == (True, "client_scoped", "Collection Agent")
    assert len(COLLECTION_AGENT_PERMISSIONS) == 12
    assert _codes(db_session, "collection_agent") == set(COLLECTION_AGENT_PERMISSIONS)


def test_supervisor_gets_nine_codes_once(db_session):
    seed_roles(db_session)
    assert len(REPLY_PERMISSIONS) == 9
    assert set(REPLY_PERMISSIONS) <= _codes(db_session, "supervisor")

    hold = db_session.query(PayflowPermissionModel).filter_by(code="hold_workflows").one()
    db_session.query(PayflowRolePermissionModel).filter_by(
        payflow_role_id=role_id(db_session, "supervisor"), permission_id=hold.id
    ).delete()
    db_session.commit()
    seed_roles(db_session)

    assert "hold_workflows" not in _codes(db_session, "supervisor")


def test_agent_role_edits_survive_the_next_start(db_session):
    seed_roles(db_session)
    resume = db_session.query(PayflowPermissionModel).filter_by(code="resume_workflows").one()
    db_session.query(PayflowRolePermissionModel).filter_by(
        payflow_role_id=role_id(db_session, "collection_agent"), permission_id=resume.id
    ).delete()
    db_session.commit()
    seed_roles(db_session)
    assert "resume_workflows" not in _codes(db_session, "collection_agent")


def test_existing_custom_role_with_same_code_is_adopted(db_session):
    edit = PayflowPermissionModel(code="edit_client", name="Edit Client", group_key="client_case_access")
    role = PayflowRoleModel(
        code="collection_agent", name="Collection Agent", scope="client_scoped", is_built_in=False
    )
    db_session.add_all([edit, role])
    db_session.flush()
    db_session.add(PayflowRolePermissionModel(payflow_role_id=role.id, permission_id=edit.id))
    db_session.commit()
    user = make_user(db_session, "agent@example.com", "collection_agent")

    seed_roles(db_session)

    db_session.refresh(role)
    assert role.is_built_in is True
    assert _codes(db_session, "collection_agent") == set(COLLECTION_AGENT_PERMISSIONS)
    membership = db_session.query(PayflowUserMembershipModel).filter_by(user_id=user.id).one()
    assert membership.payflow_role_id == role.id


def _update_agent(client, token, db, codes):
    return client.post(
        f"/payflow/roles/{role_id(db, 'collection_agent')}/update",
        headers=auth(token),
        json={"permission_codes": codes},
    )


def test_agent_role_rejects_forbidden_permission(client, db_session, admin_token):
    seed_roles(db_session)
    for code in ("modify_governance", "view_ai_audit_trail", "send_communications", "edit_client"):
        response = _update_agent(
            client, admin_token, db_session, [*COLLECTION_AGENT_PERMISSIONS, code]
        )
        assert response.status_code == 400, code
        assert code in response.json()["detail"]
    assert _codes(db_session, "collection_agent") == set(COLLECTION_AGENT_PERMISSIONS)


def test_agent_role_accepts_view_workflows(client, db_session, admin_token):
    seed_roles(db_session)
    response = _update_agent(
        client, admin_token, db_session, [*COLLECTION_AGENT_PERMISSIONS, "view_workflows"]
    )
    assert response.status_code == 200, response.text
    assert "view_workflows" in _codes(db_session, "collection_agent")


def test_client_with_only_an_agent_cannot_be_activated(reply_world):
    db = reply_world.db
    service = PayflowClientService(db)
    make_user(db, "agent@example.com", "collection_agent", [reply_world.x])
    db.expire_all()
    blocker = "Assign at least one supervisor"
    assert blocker in service._activation_blockers(reply_world.x)

    make_user(db, "boss@example.com", "supervisor", [reply_world.x])
    db.expire_all()
    assert blocker not in service._activation_blockers(reply_world.x)
    assert len(service._supervisors(reply_world.x)) == 2


def test_permission_names_match_fe_story(client, db_session, admin_token):
    seed_roles(db_session)
    response = client.get("/payflow/permissions", headers=auth(admin_token))
    assert response.status_code == 200, response.text
    group = next(g for g in response.json()["groups"] if g["group_key"] == "customer_replies")
    assert group["group_label"] == "CUSTOMER REPLIES"
    assert [p["name"] for p in group["permissions"]] == [
        "View Customer Replies",
        "View Complete Conversation History",
        "Generate AI-Assisted Drafts",
        "Correct Customer Intent",
        "Draft and Send Customer Responses",
        "Close Customer Conversations",
        "Flag and Hold Workflows",
        "Resume Workflows",
        "View AI Interaction & Audit Trail",
    ]
    assert len(_PERMISSION_SEED) == len({code for code, *_ in _PERMISSION_SEED})
