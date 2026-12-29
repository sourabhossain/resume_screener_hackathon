from django.contrib import admin
from .models import OfferTemplate, OfferLetter


@admin.register(OfferTemplate)
class OfferTemplateAdmin(admin.ModelAdmin):
    list_display = ('name', 'is_default', 'created_by', 'updated_at')


@admin.register(OfferLetter)
class OfferLetterAdmin(admin.ModelAdmin):
    list_display = ('resume', 'status', 'sent_at', 'expires_at')
    list_filter = ('status',)
    readonly_fields = ('token',)
