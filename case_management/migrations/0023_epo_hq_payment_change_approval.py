from django.db import migrations

RIGHT = 290505
ROLES = ('E-Payment Officer',)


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
            [RIGHT, list(ROLES), RIGHT],
        )


def backwards(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute('UPDATE "tblRoleRight" SET "ValidityTo" = NOW() WHERE "RightID" = %s AND "ValidityTo" IS NULL',
                       [RIGHT])


class Migration(migrations.Migration):

    dependencies = [
        ('case_management', '0022_case_reports_right'),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
