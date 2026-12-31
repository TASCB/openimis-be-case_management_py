from django.db import migrations

REPORTS = 290601
ROLE = 'PCT Officer'


def forwards(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO "tblRoleRight" ("RoleID", "RightID", "ValidityFrom", "AuditUserId")
            SELECT r."RoleID", %s, NOW(), 1 FROM "tblRole" r
            WHERE r."RoleName" = %s AND r."ValidityTo" IS NULL
              AND NOT EXISTS (SELECT 1 FROM "tblRoleRight" x WHERE x."RoleID" = r."RoleID"
                              AND x."RightID" = %s AND x."ValidityTo" IS NULL)
            """,
            [REPORTS, ROLE, REPORTS],
        )


def backwards(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE "tblRoleRight" SET "ValidityTo" = NOW()
            WHERE "RightID" = %s AND "ValidityTo" IS NULL
              AND "RoleID" IN (SELECT "RoleID" FROM "tblRole" WHERE "RoleName" = %s AND "ValidityTo" IS NULL)
            """,
            [REPORTS, ROLE],
        )


class Migration(migrations.Migration):

    dependencies = [
        ('case_management', '0024_retired_tmu_reviewer_loses_hq_approval'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
