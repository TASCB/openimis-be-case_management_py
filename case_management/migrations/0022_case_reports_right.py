from django.db import migrations

REPORTS = 290601
ROLES = ('Internal Auditor', 'PCT Manager', 'Reports Viewer')


def forwards(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO "tblRoleRight" ("RoleID", "RightID", "ValidityFrom", "AuditUserId")
            SELECT r."RoleID", %s, NOW(), 1 FROM "tblRole" r
            WHERE r."RoleName" = ANY(%s) AND r."ValidityTo" IS NULL
              AND NOT EXISTS (SELECT 1 FROM "tblRoleRight" x WHERE x."RoleID" = r."RoleID"
                              AND x."RightID" = %s AND x."ValidityTo" IS NULL)
            """,
            [REPORTS, list(ROLES), REPORTS],
        )


def backwards(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute('UPDATE "tblRoleRight" SET "ValidityTo" = NOW() WHERE "RightID" = %s AND "ValidityTo" IS NULL',
                       [REPORTS])


class Migration(migrations.Migration):

    dependencies = [
        ('case_management', '0021_report_indexes'),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
