    location ~ ^/api/relay/(attach|probe|display|audio|tabs|microphone)$ {
        proxy_set_header Host ave2.zhongjiehuang.com;
        proxy_set_header Cookie $ave_uk_relay_cookie;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $ave_connection_upgrade;
        proxy_ssl_name ave2.zhongjiehuang.com;
        proxy_ssl_server_name on;
        # This peer IP also serves other TLS hostnames with different certificates.
        proxy_ssl_session_reuse off;
        proxy_ssl_verify on;
        proxy_ssl_verify_depth 3;
        proxy_ssl_trusted_certificate /etc/ssl/certs/ca-certificates.crt;
        proxy_pass https://PEER_IPV4;
    }
