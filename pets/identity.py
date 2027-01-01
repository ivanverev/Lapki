import unicodedata

from django.contrib.auth import get_user_model
from django.contrib.auth.forms import AuthenticationForm, UsernameField
from django.db import models


def login_key(value):
    return unicodedata.normalize("NFKC", value).casefold()


def register_functions(sender, connection, **kwargs):
    if connection.vendor == "sqlite":
        connection.connection.create_function(
            "lapki_fold", 1, lambda s: login_key(s) if s is not None else None, deterministic=True
        )


class Fold(models.Func):
    function = "lapki_fold"
    output_field = models.TextField()


def accounts(value):
    return (
        get_user_model()
        .objects.alias(canonical=Fold("username"))
        .filter(canonical=login_key(value))
    )


def resolve(value):
    matches = list(accounts(value)[:2])
    return matches[0] if len(matches) == 1 else None


class LoginField(UsernameField):
    def clean(self, value):
        value = super().clean(value)
        account = resolve(value)
        return account.username if account else ""


class LoginForm(AuthenticationForm):
    username = LoginField(widget=UsernameField().widget)

    def clean(self):
        if self.cleaned_data.get("username") == "":
            raise self.get_invalid_login_error()
        return super().clean()
