from django.db import migrations

# Adding a member and changing the representative move from 290203 to 290206; every role that could do
# them keeps them, except the E-Payment Officer, who holds 290203 for account corrections only.
OLD, NEW = 290203, 290206
NOT_FOR = ('E-Payment Officer',)


def forwards(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO "tblRoleRight" ("RoleID", "RightID", "ValidityFrom", "AuditUserId")
            SELECT DISTINCT rr."RoleID", %s, NOW(), 1
            FROM "tblRoleRight" rr JOIN "tblRole" r ON r."RoleID" = rr."RoleID"
            WHERE rr."RightID" = %s AND rr."ValidityTo" IS NULL AND r."ValidityTo" IS NULL
              AND r."RoleName" <> ALL(%s)
              AND NOT EXISTS (SELECT 1 FROM "tblRoleRight" x WHERE x."RoleID" = rr."RoleID"
                              AND x."RightID" = %s AND x."ValidityTo" IS NULL)
            """,
            [NEW, OLD, list(NOT_FOR), NEW],
        )


def backwards(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute('UPDATE "tblRoleRight" SET "ValidityTo" = NOW() WHERE "RightID" = %s AND "ValidityTo" IS NULL',
                       [NEW])


class Migration(migrations.Migration):

    dependencies = [
        ('case_management', '0019_pending_update_tmu_stage_and_notes'),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
