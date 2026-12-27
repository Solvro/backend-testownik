import contextlib
import uuid

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.widgets import AutocompleteSelectMultiple
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from unfold.admin import ModelAdmin, TabularInline
from unfold.decorators import action
from unfold.enums import ActionVariant
from unfold.widgets import UnfoldAdminSelectWidget

from users.models import Term
from wrapped import config
from wrapped.aggregation import build_global_report, build_user_report, compute_ranking, term_window
from wrapped.models import WrappedReport, WrappedTopQuiz

# The reports are made while the page loads. For everyone there is `manage.py generate_wrapped`.
MAX_PEOPLE = 30


class GenerateReportsForm(forms.Form):
    users = forms.ModelMultipleChoiceField(
        label="People",
        queryset=get_user_model().objects.all(),
        help_text=f"Up to {MAX_PEOPLE}. A report that someone already has for the term is replaced.",
        widget=AutocompleteSelectMultiple(WrappedReport._meta.get_field("user"), admin.site),
    )
    term = forms.ModelChoiceField(queryset=Term.objects.none(), empty_label=None, widget=UnfoldAdminSelectWidget)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        semesters = config.started_semesters()
        self.fields["term"].queryset = Term.objects.filter(pk__in=[t.pk for t in semesters]).order_by("-start_date")
        self.fields["term"].initial = config.select_term()

    def clean_users(self):
        users = self.cleaned_data["users"]
        if len(users) > MAX_PEOPLE:
            raise forms.ValidationError(f"Choose up to {MAX_PEOPLE} people.")
        return users


class WrappedTopQuizInline(TabularInline):
    model = WrappedTopQuiz
    extra = 0


@admin.register(WrappedReport)
class WrappedReportAdmin(ModelAdmin):
    list_display = (
        "term",
        "user",
        "is_global",
        "composite_score",
        "percentile",
        "total_answers",
        "generated_at",
    )
    list_filter = ("term", "is_global")
    list_select_related = ("user", "term")
    search_fields = (
        "user__first_name",
        "user__last_name",
        "user__email",
        "user__student_number",
        "term__id",
        "term__name",
    )
    autocomplete_fields = ("user", "term")
    readonly_fields = ("generated_at",)
    # A detailed log of when someone studies; staff do not need it.
    exclude = ("activity",)
    ordering = ("-generated_at",)
    inlines = [WrappedTopQuizInline]
    actions_list = ["generate"]
    actions_detail = ["regenerate"]

    def has_generate_permission(self, request):
        return (
            self.has_add_permission(request)
            and self.has_change_permission(request)
            and request.user.has_perm("users.view_user")
        )

    @action(
        description="Generate reports",
        url_path="generate",
        permissions=["generate"],
        icon="auto_awesome",
        variant=ActionVariant.PRIMARY,
    )
    def generate(self, request):
        form = GenerateReportsForm(request.POST or None)
        if form.is_valid():
            term = form.cleaned_data["term"]
            ranking = compute_ranking(*term_window(term))
            made, without = [], []
            for user in form.cleaned_data["users"]:
                is_made = user.pk in ranking and build_user_report(user.pk, term, ranking[user.pk])
                (made if is_made else without).append(str(user))
            if made:
                self.message_user(request, f"Generated for {term.pk}: {', '.join(made)}.", messages.SUCCESS)
            if without:
                self.message_user(
                    request,
                    f"Not generated, no activity in {term.pk} or a guest account: {', '.join(without)}.",
                    messages.WARNING,
                )
            return redirect(reverse("admin:wrapped_wrappedreport_changelist"))
        return TemplateResponse(
            request,
            "admin/wrapped/wrappedreport/generate.html",
            {
                **self.admin_site.each_context(request),
                "title": "Generate reports",
                "opts": self.model._meta,
                "form": form,
            },
        )

    def has_regenerate_permission(self, request, object_id=None):
        return self.has_change_permission(request)

    @action(description="Regenerate", icon="refresh", permissions=["regenerate"])
    def regenerate(self, request, object_id):
        report = get_object_or_404(WrappedReport.objects.select_related("term", "user"), pk=object_id)
        if report.is_global:
            is_made = build_global_report(report.term)
        else:
            rank = compute_ranking(*term_window(report.term)).get(report.user_id)
            is_made = rank is not None and build_user_report(report.user_id, report.term, rank)
        if is_made:
            self.message_user(request, "Report regenerated.", messages.SUCCESS)
        else:
            self.message_user(request, "Not regenerated, there is no activity in this term.", messages.WARNING)
        return redirect(reverse("admin:wrapped_wrappedreport_change", args=[object_id]))

    def get_search_results(self, request, queryset, search_term):
        base_queryset = queryset
        queryset, may_have_duplicates = super().get_search_results(request, queryset, search_term)
        term = search_term.strip()
        if not term:
            return queryset, may_have_duplicates

        exact_user = Q()
        with contextlib.suppress(ValueError):
            exact_user |= Q(user_id=uuid.UUID(term))

        if term.isdecimal():
            exact_user |= Q(user__usos_id=int(term))

        if exact_user:
            queryset = queryset | base_queryset.filter(exact_user)
            may_have_duplicates = True

        return queryset, may_have_duplicates
