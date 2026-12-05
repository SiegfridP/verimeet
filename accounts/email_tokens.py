from django.contrib.auth.tokens import PasswordResetTokenGenerator


class OwnershipResetToken(PasswordResetTokenGenerator):
    def _make_hash_value(self, user, timestamp):
        from allauth.account.models import EmailAddress
        generation = EmailAddress.objects.filter(
            user_id=user.pk, email=user.email, verified=True, primary=True,
        ).values_list('pk', flat=True).first()
        return f'{super()._make_hash_value(user, timestamp)}:{user.session_version}:{generation}:{user.google_email_proof}'

    def check_token(self, user, token):
        from .email_ownership import verified_owner
        return bool(user and verified_owner(user) and super().check_token(user, token))
