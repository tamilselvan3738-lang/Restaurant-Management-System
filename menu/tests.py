from django.test import TestCase, Client
from django.urls import reverse
from accounts.models import User, Restaurant
from menu.models import Category, MenuItem, DietaryTag

class MenuActiveDeactiveTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.restaurant = Restaurant.objects.create(name='Test Resto', code='TR02')
        # Create Admin User
        self.admin = User.objects.create_user(
            username='admin_tester',
            email='admin@test.com',
            password='testpassword123',
            role=User.Role.ADMIN,
            restaurant=self.restaurant
        )
        # Create Staff Waiter User
        self.waiter = User.objects.create_user(
            username='waiter_tester',
            email='waiter@test.com',
            password='testpassword123',
            role=User.Role.WAITER,
            restaurant=self.restaurant
        )

        # Create Categories
        self.cat_active = Category.objects.create(
            name='Italian Mains',
            slug='italian-mains',
            display_order=1,
            is_active=True,
            restaurant=self.restaurant
        )
        self.cat_disabled = Category.objects.create(
            name='Desserts Special',
            slug='desserts-special',
            display_order=2,
            is_active=False,
            restaurant=self.restaurant
        )

        # Create Items
        self.item_active = MenuItem.objects.create(
            category=self.cat_active,
            name='Risotto Milanese',
            price=22.00,
            is_available=True,
            restaurant=self.restaurant
        )
        self.item_deactivated = MenuItem.objects.create(
            category=self.cat_active,
            name='Lasagna Tradizionale',
            price=18.50,
            is_available=False,
            restaurant=self.restaurant
        )
        self.item_in_disabled_cat = MenuItem.objects.create(
            category=self.cat_disabled,
            name='Tiramisu Classico',
            price=9.00,
            is_available=True,
            restaurant=self.restaurant
        )

    def test_menu_list_shows_only_active_items_and_categories_by_default(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('menu:list'))
        self.assertEqual(response.status_code, 200)

        # Active category should be in categories list, disabled should NOT
        categories_in_context = response.context['categories']
        self.assertIn(self.cat_active, categories_in_context)
        self.assertNotIn(self.cat_disabled, categories_in_context)

        # Only item_active should be in items
        items_in_context = response.context['items']
        self.assertIn(self.item_active, items_in_context)
        self.assertNotIn(self.item_deactivated, items_in_context)
        self.assertNotIn(self.item_in_disabled_cat, items_in_context)

    def test_search_does_not_show_deactivated_items_or_disabled_category_items(self):
        self.client.force_login(self.admin)

        # Search for deactivated item
        response = self.client.get(reverse('menu:list') + '?q=Lasagna')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['items']), 0)

        # Search for item in disabled category
        response = self.client.get(reverse('menu:list') + '?q=Tiramisu')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['items']), 0)

        # Search for active item
        response = self.client.get(reverse('menu:list') + '?q=Risotto')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['items']), 1)
        self.assertEqual(response.context['items'][0], self.item_active)

    def test_category_toggle_status_view(self):
        self.client.force_login(self.admin)

        # Deactivate active category
        response = self.client.post(reverse('menu:category_toggle_status', args=[self.cat_active.id]))
        self.assertRedirects(response, reverse('menu:categories'))
        self.cat_active.refresh_from_db()
        self.assertFalse(self.cat_active.is_active)

        # Now Risotto Milanese should NOT show on the menu or search
        menu_response = self.client.get(reverse('menu:list'))
        self.assertNotIn(self.item_active, menu_response.context['items'])

        # Reactivate category
        response = self.client.post(reverse('menu:category_toggle_status', args=[self.cat_active.id]))
        self.cat_active.refresh_from_db()
        self.assertTrue(self.cat_active.is_active)

        # Now Risotto Milanese shows up again
        menu_response = self.client.get(reverse('menu:list'))
        self.assertIn(self.item_active, menu_response.context['items'])

    def test_item_toggle_availability_deactivate_and_activate(self):
        self.client.force_login(self.admin)

        # Deactivate Risotto
        response = self.client.post(reverse('menu:item_toggle_availability', args=[self.item_active.id]))
        self.item_active.refresh_from_db()
        self.assertFalse(self.item_active.is_available)

        # It must no longer show in default active menu or search
        menu_resp = self.client.get(reverse('menu:list'))
        self.assertNotIn(self.item_active, menu_resp.context['items'])
        search_resp = self.client.get(reverse('menu:list') + '?q=Risotto')
        self.assertEqual(len(search_resp.context['items']), 0)

        # It appears under status=inactive for admin
        inactive_resp = self.client.get(reverse('menu:list') + '?status=inactive')
        self.assertIn(self.item_active, inactive_resp.context['items'])

        # Reactivate Risotto
        self.client.post(reverse('menu:item_toggle_availability', args=[self.item_active.id]))
        self.item_active.refresh_from_db()
        self.assertTrue(self.item_active.is_available)

        # Reappears in active menu
        menu_resp = self.client.get(reverse('menu:list'))
        self.assertIn(self.item_active, menu_resp.context['items'])

    def test_category_list_renders_table_without_switcher(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('menu:categories'))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')

        # Current Categories table is present
        self.assertIn('Current Categories', content)
        self.assertIn('Italian Mains', content)
        self.assertIn('Desserts Special', content)

        # Toggle buttons switcher should NOT be present
        self.assertNotIn('btnViewCards', content)
        self.assertNotIn('btnViewTable', content)
        self.assertNotIn('toggleCatView', content)
        self.assertNotIn('id="categoriesCardsView"', content)

        # Deactivate / Activate action buttons exist
        self.assertIn('Deactivate', content)
        self.assertIn('Activate', content)

    def test_category_icon_class_functionality_removed(self):
        from menu.forms import CategoryForm
        form = CategoryForm(restaurant=self.restaurant)
        self.assertNotIn('icon', form.fields)

        self.client.force_login(self.admin)

        # Create page does not render Icon Class field
        list_resp = self.client.get(reverse('menu:categories'))
        self.assertEqual(list_resp.status_code, 200)
        list_html = list_resp.content.decode('utf-8')
        self.assertNotIn('Icon Class', list_html)
        self.assertNotIn('name="icon"', list_html)

        # Creating a category succeeds without icon
        create_resp = self.client.post(reverse('menu:categories'), {
            'name': 'Chef Specials',
            'description': 'Daily curated specials',
            'display_order': 3,
            'is_active': 'on',
        }, follow=True)
        self.assertEqual(create_resp.status_code, 200)
        self.assertTrue(Category.objects.filter(restaurant=self.restaurant, name='Chef Specials').exists())

        # Edit page does not render Icon Class field and saves cleanly
        edit_url = reverse('menu:category_edit', args=[self.cat_active.id])
        edit_get = self.client.get(edit_url)
        self.assertEqual(edit_get.status_code, 200)
        edit_html = edit_get.content.decode('utf-8')
        self.assertNotIn('Icon Class', edit_html)
        self.assertNotIn('name="icon"', edit_html)

        edit_post = self.client.post(edit_url, {
            'name': 'Italian Mains Updated',
            'description': 'Classic pasta and risotto',
            'display_order': 1,
            'is_active': 'on',
        }, follow=True)
        self.assertEqual(edit_post.status_code, 200)
        self.cat_active.refresh_from_db()
        self.assertEqual(self.cat_active.name, 'Italian Mains Updated')

    def test_menu_item_removed_fields_and_check_card_alignment(self):
        from menu.forms import MenuItemForm
        form = MenuItemForm(restaurant=self.restaurant)
        self.assertNotIn('cost_price', form.fields)
        self.assertNotIn('calories', form.fields)
        self.assertNotIn('dietary_tags', form.fields)

        self.client.force_login(self.admin)

        create_url = reverse('menu:item_create')
        get_resp = self.client.get(create_url)
        self.assertEqual(get_resp.status_code, 200)
        html = get_resp.content.decode('utf-8')

        # Removed fields should not appear in form HTML
        self.assertNotIn('Cost Price', html)
        self.assertNotIn('Calories', html)
        self.assertNotIn('Dietary Tags', html)
        self.assertNotIn('name="cost_price"', html)
        self.assertNotIn('name="calories"', html)
        self.assertNotIn('name="dietary_tags"', html)

        # Checkbox cards should have aligned flex & padding classes
        self.assertIn('form-check-card d-flex align-items-start gap-3 p-3 h-100', html)

        # Creating a menu item succeeds without cost_price, calories, or dietary_tags
        post_resp = self.client.post(create_url, {
            'category': self.cat_active.id,
            'name': 'Gnocchi al Pesto',
            'description': 'Fresh basil pesto gnocchi',
            'price': '16.50',
            'preparation_time': '12',
            'diet_type': 'VEG',
            'is_available': 'on',
            'is_available_for_parcel': 'on',
        }, follow=True)
        self.assertEqual(post_resp.status_code, 200)
        self.assertTrue(MenuItem.objects.filter(restaurant=self.restaurant, name='Gnocchi al Pesto').exists())

    def test_category_dropdown_shows_only_tenant_menu_categories(self):
        from menu.forms import MenuItemForm

        other_rest = Restaurant.objects.create(name='Other Resto', code='OTR01')
        other_cat = Category.objects.create(
            name='Other Resto Burgers',
            slug='other-burgers',
            is_active=True,
            restaurant=other_rest,
        )
        orphan_cat = Category.objects.create(
            name='Dhanusha',
            slug='dhanusha-orphan',
            is_active=True,
            restaurant=None,
        )

        form = MenuItemForm(restaurant=self.restaurant)
        qs = list(form.fields['category'].queryset)
        self.assertIn(self.cat_active, qs)
        self.assertNotIn(self.cat_disabled, qs)
        self.assertNotIn(other_cat, qs)
        self.assertNotIn(orphan_cat, qs)
        self.assertEqual(form.fields['category'].empty_label, '-- Select Category --')

        # Unauthenticated/no-restaurant superuser cannot create orphan categories
        super_user = User.objects.create_user(
            username='super_cat_test',
            password='testpassword123',
            role=User.Role.ADMIN,
            is_superuser=True,
            is_staff=True,
            restaurant=None,
        )
        self.client.force_login(super_user)
        resp = self.client.post(reverse('menu:categories'), {
            'name': 'Orphan Attempt',
            'description': 'Should be blocked',
            'display_order': 1,
            'is_active': 'on',
        })
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(Category.objects.filter(name='Orphan Attempt').exists())

        # Menu list does not display cost or profit margin even if item has legacy cost_price
        self.item_active.cost_price = 8.00
        self.item_active.save(update_fields=['cost_price'])
        list_resp = self.client.get(reverse('menu:list'))
        self.assertEqual(list_resp.status_code, 200)
        list_html = list_resp.content.decode('utf-8')
        self.assertNotIn('Cost:', list_html)
        self.assertNotIn('margin', list_html)

    def test_menu_item_form_renders_diet_and_parcel_fields_and_defaults_optional_diet_type(self):
        self.client.force_login(self.admin)
        get_resp = self.client.get(reverse('menu:item_create'))
        self.assertEqual(get_resp.status_code, 200)
        html = get_resp.content.decode('utf-8')
        self.assertIn('name="diet_type"', html)
        self.assertIn('name="is_available_for_parcel"', html)

        # Submitting without diet_type or is_available_for_parcel must succeed without validation error
        post_ok = self.client.post(reverse('menu:item_create'), {
            'category': self.cat_active.id,
            'name': 'Truffle Arancini',
            'price': '16.50',
            'is_available': 'on',
        })
        self.assertEqual(post_ok.status_code, 302)
        created = MenuItem.objects.get(restaurant=self.restaurant, name='Truffle Arancini')
        self.assertEqual(created.diet_type, 'UNSPECIFIED')
        self.assertFalse(created.is_available_for_parcel)

        # Submitting with explicit diet_type and parcel flag persists both
        post_parcel = self.client.post(reverse('menu:item_create'), {
            'category': self.cat_active.id,
            'name': 'Herb Focaccia Box',
            'price': '12.00',
            'diet_type': 'VEG',
            'is_available': 'on',
            'is_available_for_parcel': 'on',
        })
        self.assertEqual(post_parcel.status_code, 302)
        parcel_item = MenuItem.objects.get(restaurant=self.restaurant, name='Herb Focaccia Box')
        self.assertEqual(parcel_item.diet_type, 'VEG')
        self.assertTrue(parcel_item.is_available_for_parcel)
