from rest_framework import serializers
from .models import (
    DeliveryZone, DigitalEntitlement, Order, OrderItem, ProductImage, ProductItem,
    ProductVariant,
)


class DeliveryZoneSerializer(serializers.ModelSerializer):
    currency = serializers.SerializerMethodField()

    def get_currency(self, obj):
        return 'GHS' if obj.country == 'ghana' else 'USD'

    class Meta:
        model  = DeliveryZone
        fields = ['id', 'country', 'location_name', 'price', 'currency']


class OrderItemSerializer(serializers.ModelSerializer):
    # `display_name` is read-only and what every customer-facing surface should
    # render — it folds in the size. `name` stays exposed because the WhatsApp
    # order path POSTs to this serializer.
    display_name = serializers.CharField(read_only=True)

    class Meta:
        model  = OrderItem
        fields = ['product_id', 'name', 'display_name', 'price', 'quantity', 'variant_label']


class OrderSerializer(serializers.ModelSerializer):
    items            = OrderItemSerializer(many=True)
    delivery_zone_id = serializers.IntegerField(write_only=True, required=False, allow_null=True)

    class Meta:
        model  = Order
        fields = [
            'full_name', 'email', 'phone', 'address', 'notes',
            'total', 'delivery_zone_id', 'delivery_fee', 'paystack_reference', 'items',
        ]


class OrderStatusSerializer(serializers.ModelSerializer):
    items         = OrderItemSerializer(many=True, read_only=True)
    delivery_zone = DeliveryZoneSerializer(read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model  = Order
        fields = [
            'id', 'full_name', 'status', 'status_display',
            'total', 'amount_usd', 'delivery_zone', 'delivery_fee',
            'items', 'created_at',
        ]


class ProductImageSerializer(serializers.ModelSerializer):
    """An extra gallery photo. Absolute URL so it works identically whether the
    page is rendered in the browser or by the build-time pre-renderer."""
    image_url = serializers.SerializerMethodField()

    class Meta:
        model  = ProductImage
        fields = ['id', 'image_url', 'alt_text', 'order']

    def get_image_url(self, obj):
        if not obj.image:
            return None
        request = self.context.get('request')
        return request.build_absolute_uri(obj.image.url) if request else obj.image.url


class ProductVariantSerializer(serializers.ModelSerializer):
    """One selectable size. `quantity` is exposed so the picker can grey out a
    sold-out size rather than hiding it — showing the full range communicates
    what's normally stocked and signals demand for what isn't."""
    in_stock = serializers.BooleanField(read_only=True)

    class Meta:
        model  = ProductVariant
        fields = ['id', 'label', 'quantity', 'in_stock']


class ProductItemSerializer(serializers.ModelSerializer):
    # Only ACTIVE variants — a deactivated size must not appear as a buyable
    # option. Filtered here rather than in the view so every caller gets the
    # same answer. `has_variants` needs no field: the frontend reads
    # `variants.length`.
    variants         = serializers.SerializerMethodField()
    images           = ProductImageSerializer(many=True, read_only=True)
    image_url        = serializers.SerializerMethodField()
    category_display = serializers.CharField(source='get_category_display', read_only=True)
    type_display     = serializers.CharField(source='get_product_type_display', read_only=True)
    stock_display    = serializers.CharField(source='get_stock_status_display', read_only=True)

    class Meta:
        model  = ProductItem
        fields = [
            'id', 'slug', 'name', 'description', 'price', 'price_usd',
            'image_url', 'images', 'variants', 'category', 'category_display',
            'product_type', 'type_display',
            'stock_status', 'stock_display', 'quantity', 'order',
        ]

    def get_variants(self, obj):
        # Iterates the prefetched list rather than re-querying, so the views'
        # prefetch_related('variants') actually pays off and this stays one
        # query for the whole list endpoint instead of one per product.
        active = [v for v in obj.variants.all() if v.is_active]
        return ProductVariantSerializer(active, many=True).data

    def get_image_url(self, obj):
        if obj.image:
            request = self.context.get('request')
            return request.build_absolute_uri(obj.image.url) if request else obj.image.url
        return None


class DigitalDownloadSerializer(serializers.ModelSerializer):
    """One owned digital product, with a freshly signed download URL.

    `url` is generated at serialization time, so every request to the account
    page returns a brand-new short-lived link. That's what lets the entitlement
    be permanent while the URL itself stays short-lived — nothing is ever
    stored or emailed that could leak the file long-term.
    """
    product_id = serializers.IntegerField(source='product.pk', read_only=True)
    name       = serializers.CharField(source='product.name', read_only=True)
    url        = serializers.SerializerMethodField()

    class Meta:
        model  = DigitalEntitlement
        fields = ['product_id', 'name', 'url', 'granted_at']

    def get_url(self, obj):
        if not obj.product.digital_file:
            return None
        return obj.product.digital_file.url
