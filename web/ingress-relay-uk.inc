    location ~ ^/api/relay/(attach|probe|display|audio|tabs|microphone)$ {
        allow PEER_IPV4;
        deny all;
        proxy_set_header Host ave2.zhongjiehuang.com;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $ave_connection_upgrade;
        proxy_pass http://127.0.0.1:8765;
    }
