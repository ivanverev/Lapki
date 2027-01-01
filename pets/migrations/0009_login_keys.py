from django.db import migrations


def report_collisions(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            "SELECT group_concat(id) FROM auth_user GROUP BY lapki_fold(username) HAVING count(*) > 1"
        )
        for (ids,) in cursor.fetchall():
            print(f"Неоднозначные логины. Проверьте и переименуйте вручную аккаунты с ID {ids}.")


class Migration(migrations.Migration):
    dependencies = [
        ("pets", "0008_alter_pet_birth_date_timepreference"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]
    operations = [
        migrations.RunPython(report_collisions, migrations.RunPython.noop),
        # Keep legacy collisions available for manual review, forbid any new ones.
        *[
            migrations.RunSQL(
                f"""CREATE TRIGGER lapki_login_{key} BEFORE {action} ON auth_user
            WHEN EXISTS (SELECT 1 FROM auth_user
              WHERE lapki_fold(username)=lapki_fold(NEW.username) {condition})
            BEGIN SELECT RAISE(ABORT, 'Duplicate normalized username'); END;""",
                f"DROP TRIGGER lapki_login_{key}",
            )
            for key, action, condition in [
                ("create", "INSERT", ""),
                ("rename", "UPDATE OF username", "AND id!=OLD.id AND OLD.username!=NEW.username"),
            ]
        ],
    ]
