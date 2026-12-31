from django.contrib.auth.decorators import login_required
from apps.rbac.permissions import perm_required
from django.core.mail import EmailMultiAlternatives
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.conf import settings

from apps.core.models import Resume
from .models import OfferLetter, OfferTemplate


@perm_required("offer_letters.view")
def template_list(request):
    templates = OfferTemplate.objects.all()
    return render(request, 'offer_letters/template_list.html', {'templates': templates})


@perm_required("offer_letters.add")
def template_create(request):
    if request.method == 'POST':
        tpl = OfferTemplate.objects.create(
            name=request.POST.get('name', '').strip(),
            body=request.POST.get('body', '').strip(),
            is_default='is_default' in request.POST,
            created_by=request.user,
        )
        return redirect('offer_letters:template_list')
    return render(request, 'offer_letters/template_form.html', {'editing': False})


@perm_required("offer_letters.edit")
def template_edit(request, pk):
    tpl = get_object_or_404(OfferTemplate, pk=pk)
    if request.method == 'POST':
        tpl.name = request.POST.get('name', '').strip()
        tpl.body = request.POST.get('body', '').strip()
        tpl.is_default = 'is_default' in request.POST
        tpl.save()
        return redirect('offer_letters:template_list')
    return render(request, 'offer_letters/template_form.html', {'tpl': tpl, 'editing': True})


@perm_required("offer_letters.delete")
def template_delete(request, pk):
    tpl = get_object_or_404(OfferTemplate, pk=pk)
    if request.method == 'POST':
        tpl.delete()
    return redirect('offer_letters:template_list')


@perm_required("offer_letters.add")
def create(request, uuid):
    resume = get_object_or_404(Resume, uuid=uuid)
    templates = OfferTemplate.objects.all()
    default_tpl = templates.filter(is_default=True).first()

    if request.method == 'POST':
        tpl_id = request.POST.get('template')
        tpl = OfferTemplate.objects.filter(pk=tpl_id).first() if tpl_id else None

        offer = OfferLetter(
            resume=resume,
            template=tpl,
            body_html=request.POST.get('body_html', '').strip() or (tpl.body if tpl else ''),
            salary=request.POST.get('salary', '').strip(),
            start_date=request.POST.get('start_date') or None,
            department=request.POST.get('department', '').strip(),
            position=request.POST.get('position', '').strip(),
            additional_terms=request.POST.get('additional_terms', '').strip(),
            created_by=request.user,
        )
        offer.set_default_expiry()
        offer.save()
        return redirect('offer_letters:detail', pk=offer.pk)

    context = {
        'resume': resume,
        'templates': templates,
        'default_template': default_tpl,
    }
    return render(request, 'offer_letters/create.html', context)


@perm_required("offer_letters.view")
def detail(request, pk):
    offer = get_object_or_404(OfferLetter, pk=pk)
    return render(request, 'offer_letters/detail.html', {'offer': offer})


@perm_required("offer_letters.edit")
def send_offer(request, pk):
    offer = get_object_or_404(OfferLetter, pk=pk)
    if request.method != 'POST' or offer.status not in (OfferLetter.DRAFT, OfferLetter.COUNTER):
        return redirect('offer_letters:detail', pk=pk)

    candidate_email = offer.resume.email
    if not candidate_email:
        offer.email_error = 'No candidate email on file.'
        offer.save(update_fields=['email_error'])
        return redirect('offer_letters:detail', pk=pk)

    accept_url = request.build_absolute_uri(
        reverse('offer_letters:respond', kwargs={'token': offer.token})
    )
    context = {
        'offer': offer,
        'rendered_body': offer.render_body(),
        'accept_url': accept_url,
        'candidate_name': offer.resume.candidate_name or 'Candidate',
        'job_title': offer.resume.job.title,
    }

    try:
        message = EmailMultiAlternatives(
            subject=f'Offer Letter – {offer.resume.job.title} at RecruitAI',
            body=render_to_string('offer_letters/email/offer.txt', context),
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[candidate_email],
            reply_to=[settings.CAREERS_REPLY_TO],
        )
        message.attach_alternative(
            render_to_string('offer_letters/email/offer.html', context), 'text/html'
        )
        message.send()
    except Exception as exc:
        offer.email_error = str(exc)[:500]
        offer.save(update_fields=['email_error'])
        return redirect('offer_letters:detail', pk=pk)

    offer.status = OfferLetter.SENT
    offer.sent_at = timezone.now()
    offer.sent_by = request.user
    offer.email_error = ''
    if not offer.expires_at:
        offer.set_default_expiry()
    offer.save()
    return redirect('offer_letters:detail', pk=pk)


@perm_required("offer_letters.edit")
def withdraw(request, pk):
    offer = get_object_or_404(OfferLetter, pk=pk)
    if request.method == 'POST' and offer.status in (OfferLetter.DRAFT, OfferLetter.SENT, OfferLetter.COUNTER):
        offer.status = OfferLetter.WITHDRAWN
        offer.save(update_fields=['status', 'updated_at'])
    return redirect('offer_letters:detail', pk=pk)


def respond(request, token):
    offer = get_object_or_404(OfferLetter, token=token)

    if offer.is_expired and offer.status == OfferLetter.SENT:
        offer.status = OfferLetter.EXPIRED
        offer.save(update_fields=['status', 'updated_at'])

    if offer.status != OfferLetter.SENT:
        return render(request, 'offer_letters/respond_closed.html', {'offer': offer})

    if request.method == 'POST':
        action = request.POST.get('action')
        from config.client_ip import client_ip as _get_ip
        client_ip = _get_ip(request)

        if action == 'accept':
            offer.status = OfferLetter.ACCEPTED
            offer.accepted_at = timezone.now()
            offer.candidate_signature = request.POST.get('signature', '').strip()
            offer.candidate_ip = client_ip
            offer.save()
            return render(request, 'offer_letters/respond_done.html', {'offer': offer, 'accepted': True})

        elif action == 'decline':
            offer.status = OfferLetter.DECLINED
            offer.declined_at = timezone.now()
            offer.candidate_ip = client_ip
            offer.save()
            return render(request, 'offer_letters/respond_done.html', {'offer': offer, 'accepted': False})

        elif action == 'counter':
            offer.status = OfferLetter.COUNTER
            offer.counter_offer_text = request.POST.get('counter_text', '').strip()
            offer.counter_offer_at = timezone.now()
            offer.candidate_ip = client_ip
            offer.save()
            return render(request, 'offer_letters/respond_done.html', {'offer': offer, 'counter': True})

    context = {
        'offer': offer,
        'rendered_body': offer.render_body(),
    }
    return render(request, 'offer_letters/respond.html', context)


@perm_required("offer_letters.view")
def list_for_resume(request, uuid):
    resume = get_object_or_404(Resume, uuid=uuid)
    offers = resume.offer_letters.all()
    return render(request, 'offer_letters/partials/offer_list.html', {
        'offers': offers, 'resume': resume,
    })
