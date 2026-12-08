from django.contrib.auth.backends import ModelBackend
from django.contrib.auth import get_user_model
from django.db.models import Q

User = get_user_model()


class MultiCredentialBackend(ModelBackend):
    """
    Restaurant authentication backend allowing staff and admins to log in
    using Username or Email Address:
      1. Username (scoped by organization if duplicate exists across restaurants)
      2. Email Address (globally unique)
    """

    def authenticate(self, request, username=None, password=None, organization=None, **kwargs):
        if not username or not password:
            return None

        identifier = str(username).strip()
        raw_secret = str(password)
        org_code = str(organization).strip() if organization else None

        # Support embedded organization syntax (e.g. REST-0001/rahul or REST-0001\rahul)
        if not org_code:
            if '/' in identifier:
                org_part, user_part = identifier.split('/', 1)
                org_code = org_part.strip()
                identifier = user_part.strip()
            elif '\\' in identifier:
                org_part, user_part = identifier.split('\\', 1)
                org_code = org_part.strip()
                identifier = user_part.strip()

        # Query matching user
        if '@' in identifier:
            # Email lookup
            users = User.objects.filter(email__iexact=identifier)
            if org_code:
                users = users.filter(
                    Q(restaurant__code__iexact=org_code) |
                    Q(restaurant__name__iexact=org_code)
                )
        else:
            # Username lookup (case-insensitive normalized)
            norm = identifier.lower()
            if org_code:
                users = User.objects.filter(
                    normalized_username=norm
                ).filter(
                    Q(restaurant__code__iexact=org_code) |
                    Q(restaurant__name__iexact=org_code)
                )
            else:
                matching = User.objects.filter(normalized_username=norm).select_related('restaurant')[:10]
                if len(matching) == 1:
                    users = matching
                else:
                    # Multiple accounts share this username across different restaurants.
                    # Resolve by validating password only (never short PINs) against active tenants.
                    candidates = []
                    for cand in matching:
                        if getattr(cand, 'is_suspended', False):
                            continue
                        if not cand.is_superuser and getattr(cand, 'restaurant', None):
                            if cand.restaurant.status == 'SUSPENDED':
                                continue
                        if cand.check_password(raw_secret) and self.user_can_authenticate(cand):
                            candidates.append(cand)
                    if len(candidates) == 1:
                        return candidates[0]
                    return None

        user = users[0] if isinstance(users, list) else users.first()
        if not user:
            return None

        # Verify full password on web authentication (PIN login is restricted to POS/table verification)
        password_valid = user.check_password(raw_secret)

        if password_valid and self.user_can_authenticate(user):
            # Check if user is suspended
            if getattr(user, 'is_suspended', False):
                return None
            # Check if restaurant tenant is suspended (non-superadmins)
            if not user.is_superuser and getattr(user, 'restaurant', None):
                if user.restaurant.status == 'SUSPENDED':
                    return None
            return user

        return None
