from django.db import migrations

RIGHT = 290503
ROLE = 'TMU Reviewer'


def forwards(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE "tblRoleRight" SET "ValidityTo" = NOW()
            WHERE "RightID" = %s AND "ValidityTo" IS NULL
              AND "RoleID" IN (SELECT "RoleID" FROM "tblRole" WHERE "RoleName" = %s AND "ValidityTo" IS NULL)
            """,
            [RIGHT, ROLE],
        )


class Migration(migrations.Migration):

    dependencies = [
        ('case_management', '0023_epo_hq_payment_change_approval'),
    ]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
