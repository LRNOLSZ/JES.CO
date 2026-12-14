import secrets

from django.core.validators import FileExtensionValidator
from django.db import models
from django.utils import timezone
from django.utils.text import slugify
from imagekit.models import ProcessedImageField
from imagekit.processors import ResizeToFit

from jesrestudio_backend.storage_backends import get_private_storage


class ProductItem(models.Model):

    CATEGORY_CHOICES = [
        ('makeup',      'Makeup Sets'),
        ('skincare',    'Skincare Sets'),
        ('collections', 'Curated Collections'),
    ]

    STOCK_CHOICES = [
        ('in_stock',    'In Stock'),
        ('out_of_stock','Out of Stock'),
        ('coming_soon', 'Coming Soon'),
    ]

    # Fulfilment type — this is BEHAVIOUR, deliberately separate from `category`,
    # which is only merchandising (which page the item appears on). A digital item
    # needs no address, no delivery fee and no stock; a physical one needs all
    # three. Keeping these apart is what stops `if category == ...` logic spreading
    # through the codebase every time a new product line is added.
    TYPE_CHOICES = [
        ('physical', 'Physical'),
        ('digital',  'Digital (download)'),
    ]

    name         = models.CharField(max_length=200)
    slug         = models.SlugField(max_length=220, unique=True, blank=True,
                     help_text='URL for this product\'s own page, e.g. /product/velvet-wrap-dress. '
                               'Generated from the name automatically — leave blank.')
    description  = models.TextField()
    price        = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True,
                     help_text='Price in GHS')
    price_usd    = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True,
                     help_text='Price in USD, shown to USA-region visitors instead of the GHS price above. Leave blank to fall back to the GHS price.')
    image        = ProcessedImageField(
                     upload_to='products/',
                     processors=[ResizeToFit(800, 800)],
                     format='WEBP',
                     options={'quality': 88},
                     help_text='Product photo — will be auto-converted to WebP',
                   )
    category     = models.CharField(max_length=20, choices=CATEGORY_CHOICES)
    product_type = models.CharField(max_length=10, choices=TYPE_CHOICES, default='physical',
                     help_text='Digital items are delivered as a download — no delivery fee, '
                               'no address and no stock tracking.')
    digital_file = models.FileField(
                     upload_to='digital/',
                     storage=get_private_storage,
                     blank=True,
                     validators=[FileExtensionValidator(['pdf'])],
                     help_text='PDF only. Required for digital products. Stored privately — '
                               'customers only ever receive a short-lived signed link, never '
                               'a public URL.',
                   )
    stock_status = models.CharField(max_length=20, choices=STOCK_CHOICES, default='in_stock')
    quantity     = models.PositiveIntegerField(default=0,
                     help_text='Units in stock. Auto-syncs Stock Status below — flips to Out of Stock at 0. '
                               'If this product has sizes, leave this alone: it becomes the total of '
                               'its sizes, maintained automatically. Set stock per size in the Sizes tab.')
    order        = models.PositiveIntegerField(default=0,
                     help_text='Lower number appears first')
    is_active    = models.BooleanField(default=True,
                     help_text='Uncheck to hide from the website without deleting')
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering            = ['order', '-created_at']
        verbose_name        = 'Product Item'
        verbose_name_plural = 'Product Items'

    def clean(self):
        # A digital product with no file attached would sell perfectly well and
        # then have nothing to deliver — the customer pays and gets an empty
        # downloads list. Caught here so the admin refuses to save it at all.
        from django.core.exceptions import ValidationError
        if self.product_type == 'digital' and not self.digital_file:
            raise ValidationError({
                'digital_file': 'A digital product needs a PDF attached, otherwise '
                                'customers would pay and receive nothing.'
            })
        # A PDF has no size. Guarded so the fulfilment boundary stays clean rather
        # than relying on nobody ever adding a variant to a download by mistake.
        if self.product_type == 'digital' and self.pk and self.variants.exists():
            raise ValidationError({
                'product_type': 'This product has sizes, so it cannot be a digital '
                                'download. Remove its sizes first.'
            })
        super().clean()

    def _unique_slug(self):
        """Slug from the name, with a numeric suffix if that's already taken.

        ⚠️ Deliberately more careful than the CourseTier/Course pattern, which
        does a bare slugify(). Those get away with it because their titles are
        unique; ProductItem.name has NO unique constraint, so two "Gold Set"
        products in different categories would collide and raise IntegrityError
        on save — in the admin, with a 500, while she's adding stock.
        """
        base = slugify(self.name) or 'product'
        base = base[:200]
        candidate = base
        n = 2
        taken = ProductItem.objects.exclude(pk=self.pk)
        while taken.filter(slug=candidate).exists():
            candidate = f'{base}-{n}'
            n += 1
        return candidate

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = self._unique_slug()

        # Physical items only, and only when stock isn't owned by variants.
        #
        # Two separate traps closed here, both the SAME bug shape — save() hiding
        # a product whose `quantity` is legitimately 0:
        #   - digital: has no stock at all, sits at 0 forever.
        #   - variants: `quantity` is a derived SUM maintained by
        #     recalculate_variant_stock(). A new variant product is at 0 until
        #     its sizes are added, so without this guard it would flip itself to
        #     'out_of_stock' on first save and never recover.
        # `self.pk and` is required — a brand-new unsaved instance has no pk, so
        # self.variants has nothing to query against.
        owns_own_stock = not (self.pk and self.variants.exists())
        if self.product_type == 'physical' and owns_own_stock:
            if self.quantity <= 0 and self.stock_status == 'in_stock':
                self.stock_status = 'out_of_stock'
            elif self.quantity > 0 and self.stock_status == 'out_of_stock':
                self.stock_status = 'in_stock'
        super().save(*args, **kwargs)

    def recalculate_variant_stock(self):
        """Re-derive `quantity` and `stock_status` from this product's variants.

        Variants hold the truth for a product that has them; `quantity` is a
        denormalised sum kept in step with them, which is what lets every
        existing stock badge, admin column and the cart's stock check keep
        working unchanged — only the *decrement* has to know about sizes.

        Writes through a queryset `.update()` rather than `save()` on purpose, so
        it can't re-enter the save-time status logic above (which would fight it).
        Call this after ANY change to a variant's quantity or is_active.
        """
        from django.db.models import Sum
        if not self.pk:
            return
        total = (self.variants.filter(is_active=True)
                 .aggregate(total=Sum('quantity'))['total'] or 0)

        # 'coming_soon' is a deliberate manual state ("photographed, not for sale
        # yet"), so stock arriving must not silently publish it. Same special-case
        # that _decrement_stock already respects.
        updates = {'quantity': total}
        if self.stock_status != 'coming_soon':
            updates['stock_status'] = 'in_stock' if total > 0 else 'out_of_stock'

        ProductItem.objects.filter(pk=self.pk).update(**updates)
        self.quantity = total
        if 'stock_status' in updates:
            self.stock_status = updates['stock_status']

    @property
    def is_digital(self):
        return self.product_type == 'digital'

    @property
    def has_variants(self):
        """Whether this product's stock is tracked per size.

        A capability, never a category rule — a ring has sizes, a scarf doesn't,
        and both are accessories. Hits the DB, so don't call it inside a loop;
        prefer a prefetched `variants` list where one is available.
        """
        return bool(self.pk) and self.variants.filter(is_active=True).exists()

    def __str__(self):
        return f'{self.get_category_display()} — {self.name}'


class ProductImage(models.Model):
    """Extra photos for a product, beyond its primary `ProductItem.image`.

    Optional by design: `ProductItem.image` remains the single thumbnail used in
    listings and the cart, so every existing product keeps working untouched and
    nothing has to be backfilled. A product with no rows here simply shows one
    photo, exactly as before.

    This exists for fashion — nobody buys a dress from a single 4:3 thumbnail;
    they want front, back, detail and on-model. Makeup and skincare sets will
    mostly never have extras, and that's fine: it's an optional capability per
    product, not a rule about a category.
    """
    product = models.ForeignKey(ProductItem, on_delete=models.CASCADE, related_name='images')
    image   = ProcessedImageField(
                upload_to='products/gallery/',
                processors=[ResizeToFit(1200, 1200)],
                format='WEBP',
                options={'quality': 88},
                help_text='Additional product photo — auto-converted to WebP. '
                          'Larger than the thumbnail since these are viewed full-size.',
              )
    alt_text = models.CharField(max_length=200, blank=True,
                 help_text='Describes the photo for screen readers and image search, '
                           'e.g. "back view of the velvet wrap dress". Optional.')
    order    = models.PositiveIntegerField(default=0, help_text='Lower number appears first')

    class Meta:
        ordering            = ['order', 'pk']
        verbose_name        = 'Product Image'
        verbose_name_plural = 'Product Images'

    def __str__(self):
        return f'{self.product.name} — image {self.order}'


class ProductVariant(models.Model):
    """One size of a product, with its own stock count.

    Exists because "3 dresses in stock" is useless if all three are size S and
    the buyer wants L — overselling a size means a real refund, since Maame Ama
    holds actual garments.

    **No price field, on purpose.** One price per product means the whole
    price-verification path in `products/views.py` needs no changes at all for
    fashion — and that is precisely the code that carried F-01 (negative
    quantity) and F-17 (zero price). If per-size pricing is ever genuinely
    needed, it is a separate change that must come with its own tests.

    Like `ProductImage`, this is an optional capability **per product**, never a
    rule about a category: a ring has sizes, a scarf doesn't, both are
    accessories. Makeup sets simply never get variants.
    """
    product   = models.ForeignKey(ProductItem, on_delete=models.CASCADE, related_name='variants')
    label     = models.CharField(max_length=50,
                  help_text='Free text, whatever fits the product — "S", "M", "41", "One Size".')
    quantity  = models.PositiveIntegerField(default=0,
                  help_text='Units of THIS size in stock. The product\'s overall '
                            'stock count is the total of its sizes, kept in sync '
                            'automatically — edit it here, not on the product.')
    order     = models.PositiveIntegerField(default=0, help_text='Lower number appears first')
    is_active = models.BooleanField(default=True,
                  help_text='Uncheck to stop offering this size without losing its '
                            'stock count or deleting it.')

    class Meta:
        ordering            = ['order', 'pk']
        verbose_name        = 'Size / Variant'
        verbose_name_plural = 'Sizes / Variants'
        constraints = [
            # Two rows both labelled "M" would show as duplicate buttons with
            # separately-tracked stock — one would always be wrong.
            models.UniqueConstraint(fields=['product', 'label'],
                                    name='uniq_variant_label_per_product'),
        ]

    def __str__(self):
        return f'{self.product.name} — {self.label}'

    @property
    def in_stock(self):
        return self.is_active and self.quantity > 0

    # save/delete both re-derive the parent's denormalised total. Without this
    # the sum drifts the moment a size is restocked or removed, and the shop
    # would show stock that doesn't exist (or hide stock that does).
    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self.product.recalculate_variant_stock()

    def delete(self, *args, **kwargs):
        product = self.product
        super().delete(*args, **kwargs)
        product.recalculate_variant_stock()


class DeliveryZone(models.Model):
    COUNTRY_CHOICES = [('ghana', 'Ghana'), ('usa', 'USA')]

    country       = models.CharField(max_length=10, choices=COUNTRY_CHOICES)
    location_name = models.CharField(max_length=200, help_text='e.g. Accra, Kumasi, New York')
    price         = models.DecimalField(max_digits=8, decimal_places=2,
                      help_text='Delivery fee in GHS (Ghana) or USD (USA)')
    is_active     = models.BooleanField(default=True)
    order         = models.PositiveIntegerField(default=0, help_text='Lower number appears first')

    class Meta:
        ordering            = ['country', 'order', 'location_name']
        verbose_name        = 'Delivery Zone'
        verbose_name_plural = 'Delivery Zones'

    def __str__(self):
        return f'{self.get_country_display()} — {self.location_name} ({"GHS" if self.country == "ghana" else "USD"} {self.price})'


class Order(models.Model):

    STATUS_CHOICES = [
        ('pending',    'Pending'),
        ('confirmed',  'Confirmed'),
        ('processing', 'Processing'),
        ('shipped',    'Shipped'),
        ('delivered',  'Delivered'),
        ('cancelled',  'Cancelled'),
    ]

    full_name           = models.CharField(max_length=200)
    email               = models.EmailField()
    phone               = models.CharField(max_length=30)
    address             = models.TextField(blank=True)
    notes               = models.TextField(blank=True)
    status              = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    total               = models.CharField(max_length=50, help_text='Display total e.g. GHS 350')
    amount_ghs          = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True,
                            help_text='Real numeric amount charged via Paystack. Null for WhatsApp/manual orders.')
    amount_usd          = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True,
                            help_text='USD-equivalent total quoted at checkout for USA orders. Null for Ghana/WhatsApp orders.')
    delivery_zone       = models.ForeignKey(DeliveryZone, on_delete=models.SET_NULL, null=True, blank=True, related_name='orders')
    delivery_fee        = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    paystack_reference  = models.CharField(max_length=100, blank=True)
    tracking_token      = models.CharField(max_length=96, unique=True, null=True, blank=True,
                            help_text='Opaque token for the emailed order-tracking link — keeps '
                                       'the customer\'s email out of a URL that ends up in browser '
                                       'history and server logs. Auto-generated on creation.')
    created_at          = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering            = ['-created_at']
        verbose_name        = 'Order'
        verbose_name_plural = 'Orders'

    def __str__(self):
        return f'Order #{self.pk} — {self.full_name} ({self.status})'

    def save(self, *args, **kwargs):
        if not self.pk and not self.tracking_token:
            self.tracking_token = secrets.token_hex(48)
        super().save(*args, **kwargs)


class OrderItem(models.Model):
    order      = models.ForeignKey(Order, related_name='items', on_delete=models.CASCADE)
    product_id = models.IntegerField()
    name       = models.CharField(max_length=200)
    price      = models.CharField(max_length=50)
    quantity   = models.PositiveIntegerField(default=1)
    # Which size was bought, snapshotted as text at checkout — deliberately NOT
    # a FK to ProductVariant, matching `product_id`/`name`/`price` above. An
    # order must stay readable years later even if that size is restocked,
    # relabelled or deleted. Blank for any product without sizes.
    variant_label = models.CharField(max_length=50, blank=True)

    class Meta:
        verbose_name        = 'Order Item'
        verbose_name_plural = 'Order Items'

    @property
    def display_name(self):
        """What the customer and Maame Ama should see — "Velvet Wrap Dress — M".

        Single source for this so the receipt email, tracking page, /my-orders
        and the admin can't drift into showing the size differently (or, worse,
        one of them not showing it at all and her shipping the wrong size).
        """
        return f'{self.name} — {self.variant_label}' if self.variant_label else self.name

    def __str__(self):
        return f'{self.display_name} x{self.quantity}'


class DigitalEntitlement(models.Model):
    """
    Permanent proof that an email owns a digital product.

    Deliberately a real row rather than something derived from OrderItem, for
    three reasons: a refund can revoke one entitlement without touching order
    history; Maame Ama can gift a product with no order at all; and it mirrors
    how CoursePurchase already works for course access.

    Unlike CoursePurchase there is NO expiry — a bought PDF is owned forever.
    What expires is the signed download URL, which is re-minted on every visit.
    """
    email      = models.EmailField(db_index=True)
    product    = models.ForeignKey(ProductItem, on_delete=models.CASCADE, related_name='entitlements')
    order      = models.ForeignKey(Order, on_delete=models.SET_NULL, null=True, blank=True,
                   related_name='entitlements',
                   help_text='The order this came from. Blank for manually granted/gifted access.')
    granted_at = models.DateTimeField(auto_now_add=True)
    is_active  = models.BooleanField(default=True,
                   help_text='Uncheck to revoke access (e.g. after a refund) without deleting '
                             'the record.')

    class Meta:
        ordering            = ['-granted_at']
        unique_together     = ('email', 'product')
        verbose_name        = 'Digital Entitlement'
        verbose_name_plural = 'Digital Entitlements'

    def __str__(self):
        return f'{self.email} — {self.product.name}'


class ShopAccessToken(models.Model):
    """
    One-time magic link for the customer account page. Expires in 24 hours.

    Mirrors CourseAccessToken (courses/models.py) but is kept separate so shop
    access and course access stay independent — a shop customer who has never
    bought a course should not receive a course session, and vice versa.
    """
    email      = models.EmailField(db_index=True)
    token      = models.CharField(max_length=96, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    is_used    = models.BooleanField(default=False)

    class Meta:
        ordering            = ['-created_at']
        verbose_name        = 'Shop Access Token'
        verbose_name_plural = 'Shop Access Tokens'

    def __str__(self):
        return f'{self.email} — {"used" if self.is_used else "unused"}'

    @property
    def is_expired(self):
        return timezone.now() > self.expires_at

    @classmethod
    def create_for_email(cls, email, expiry_hours=24):
        cls.objects.filter(email=email, is_used=False).update(is_used=True)
        return cls.objects.create(
            email=email,
            token=secrets.token_hex(48),
            expires_at=timezone.now() + timezone.timedelta(hours=expiry_hours),
        )


class ShopSession(models.Model):
    """
    Active account-page session for a customer email.

    ⚠️ Intentionally NOT reusing CourseSession. That model caps sessions at 2 per
    email and expires them after 8 hours — a deliberate anti-sharing limit on
    concurrent *video streams*. Neither rule makes sense for reading your own
    order history: a customer checking an order on both phone and laptop would
    silently evict a session, and everyone would be logged out after 8 hours just
    for looking at a delivery status. So: long expiry, no device cap.
    """
    email       = models.EmailField(db_index=True)
    session_key = models.CharField(max_length=96, unique=True)
    device_hint = models.CharField(max_length=200, blank=True)
    created_at  = models.DateTimeField(auto_now_add=True)
    last_seen   = models.DateTimeField(auto_now=True)
    expires_at  = models.DateTimeField()

    class Meta:
        ordering            = ['-last_seen']
        verbose_name        = 'Shop Session'
        verbose_name_plural = 'Shop Sessions'

    def __str__(self):
        return f'{self.email} — {self.device_hint[:60] or "unknown device"}'

    @property
    def is_expired(self):
        return timezone.now() > self.expires_at

    @classmethod
    def create_for_email(cls, email, device_hint='', expiry_days=30):
        return cls.objects.create(
            email=email,
            session_key=secrets.token_hex(48),
            device_hint=device_hint[:200],
            expires_at=timezone.now() + timezone.timedelta(days=expiry_days),
        )
