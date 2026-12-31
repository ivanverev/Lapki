from django.contrib import admin

from .models import (
    BotUpdate,
    Digest,
    DispatchStatus,
    EnabledPeriod,
    FamilyCancellation,
    FamilyRule,
    Pairing,
    Reminder,
    Subscription,
    TelegramAccount,
)


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Pairing)
class PairingAdmin(ReadOnlyAdmin):
    list_display = ("user", "expires_at", "attempts")
    search_fields = ("user__username",)
    exclude = ("token_hash", "code_hash", "chat_id")


@admin.register(TelegramAccount)
class AccountAdmin(ReadOnlyAdmin):
    list_display = ("user", "username", "enabled_since", "blocked")
    search_fields = ("user__username", "username")
    exclude = ("chat_id",)


@admin.register(EnabledPeriod)
class EnabledPeriodAdmin(ReadOnlyAdmin):
    list_display = ("account", "started_at", "ended_at")
    list_select_related = ("account",)
    search_fields = ("account__user__username",)


@admin.register(Subscription)
class SubscriptionAdmin(ReadOnlyAdmin):
    list_display = ("account", "pet", "started_at")
    search_fields = ("account__user__username", "pet__name")


@admin.register(Digest)
class DigestAdmin(ReadOnlyAdmin):
    list_display = ("user", "kind", "day", "due_at", "state", "attempts")
    list_filter = ("kind", "state")
    list_select_related = ("account__user",)
    search_fields = ("account__user__username", "kind")
    fields = ("user", "kind", "day", "due_at", "state", "next_try", "attempts")
    readonly_fields = ("user",)

    @admin.display(description="Получатель")
    def user(self, obj):
        return obj.account.user


@admin.register(FamilyRule)
class FamilyRuleAdmin(ReadOnlyAdmin):
    list_display = ("pet", "primary_user", "backup_user", "delay_minutes", "started_at")
    list_select_related = ("pet", "responsible__account__user", "backup__account__user")
    search_fields = (
        "pet__name",
        "responsible__account__user__username",
        "backup__account__user__username",
    )
    fields = list_display
    readonly_fields = ("primary_user", "backup_user")

    @admin.display(description="Ответственный")
    def primary_user(self, obj):
        return obj.responsible.account.user

    @admin.display(description="Кого предупредить")
    def backup_user(self, obj):
        return obj.backup.account.user


@admin.register(FamilyCancellation)
class FamilyCancellationAdmin(ReadOnlyAdmin):
    list_display = ("pet", "reason")
    search_fields = ("pet__name",)
    list_filter = ("reason",)


@admin.register(Reminder)
class ReminderAdmin(ReadOnlyAdmin):
    list_display = ("intake", "recipient", "due_at", "state", "repeat", "attempts", "sent_at")
    list_filter = ("state", "repeat")
    list_select_related = ("subscription__account", "intake__prescription")
    search_fields = ("subscription__account__user__username", "subscription__pet__name")

    @admin.display(description="Получатель")
    def recipient(self, obj):
        return obj.subscription.account


@admin.register(BotUpdate)
class BotUpdateAdmin(ReadOnlyAdmin):
    list_display = ("id", "received_at")
    search_fields = ("=id",)


@admin.register(DispatchStatus)
class DispatchStatusAdmin(ReadOnlyAdmin):
    list_display = ("bot", "checked_at", "recovery_from", "history_start")
    search_fields = ("bot",)
