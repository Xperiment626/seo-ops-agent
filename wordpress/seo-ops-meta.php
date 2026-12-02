<?php
/**
 * Plugin Name: SEO Ops meta bridge
 * Description: Lets the seo-ops agent update SEO title, meta description and product JSON-LD through the REST API. Drop into wp-content/mu-plugins/.
 * Version: 0.1.0
 * Author: Iñaki Manosalvas
 *
 * - Exposes Yoast's _yoast_wpseo_title / _yoast_wpseo_metadesc and a _seo_ops_jsonld field on pages, posts and WooCommerce products.
 * - Only users who can edit the post can write them (use an Application Password for a dedicated Editor user).
 * - Prints _seo_ops_jsonld in <head> after validating that it is a JSON object with @context and @type.
 */

if (!defined('ABSPATH')) { exit; }

add_action('init', function () {
    $keys = ['_yoast_wpseo_title', '_yoast_wpseo_metadesc', '_seo_ops_jsonld'];
    foreach (['page', 'post', 'product'] as $type) {
        foreach ($keys as $key) {
            register_post_meta($type, $key, [
                'type'              => 'string',
                'single'            => true,
                'show_in_rest'      => true,
                'sanitize_callback' => $key === '_seo_ops_jsonld' ? 'seo_ops_sanitize_jsonld' : 'sanitize_text_field',
                'auth_callback'     => function ($allowed, $meta_key, $post_id) {
                    return current_user_can('edit_post', $post_id);
                },
            ]);
        }
    }
});

function seo_ops_sanitize_jsonld($value) {
    $data = json_decode((string) $value, true);
    if (!is_array($data) || empty($data['@context']) || empty($data['@type'])) {
        return '';
    }
    // Slashes stay escaped so a value can never close the <script> tag.
    return wp_json_encode($data, JSON_UNESCAPED_UNICODE);
}

add_action('wp_head', function () {
    if (!is_singular()) { return; }
    $json = get_post_meta(get_queried_object_id(), '_seo_ops_jsonld', true);
    if ($json) {
        echo '<script type="application/ld+json">' . seo_ops_sanitize_jsonld($json) . "</script>\n";
    }
}, 20);
