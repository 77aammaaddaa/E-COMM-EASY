/**
 * WhatsApp Chat Widget - Dynamic Options Supported (SPA Ready)
 * Version: 4.2
 * GitHub: https://github.com/77aammaaddaa/E-COMM-EASY/blob/main/WHATSAPP-BUTON.JS
 */

(function () {
    var isWidgetCreated = false;

    function onBodyReady(callback) {
        if (document.body) {
            callback();
        } else {
            document.addEventListener('DOMContentLoaded', callback, { once: true });
        }
    }

    function escapeHtml(str) {
        return String(str == null ? '' : str)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function formatWelcomeText(str) {
        // السماح بوسم <br> فقط وتأمين باقي النص
        return escapeHtml(str)
            .replace(/&lt;br\s*\/?&gt;/gi, '<br/>')
            .replace(/\n/g, '<br/>');
    }

    function buildWhatsappUrl(phone, template) {
        var cleanPhone = String(phone || '').replace(/[^0-9]/g, '');
        var rawMsg = String(template || '')
            .replace(/\{\{page_link\}\}|__page_link__/g, window.location.href)
            .replace(/\{\{page_title\}\}|__page_title__/g, document.title || '');
        return 'https://api.whatsapp.com/send?phone=' + cleanPhone + '&text=' + encodeURIComponent(rawMsg);
    }

    function safeNumber(val, fallback) {
        var n = parseInt(val, 10);
        return isNaN(n) ? fallback : n;
    }

    window.CreateWhatsappChatWidget = function (option) {
        option = option || {};
        if (option.enabled === false) return;

        var defaultOption = {
            brandSetting: {
                autoShow: false,
                backgroundColor: '#e68600',
                brandImg: 'https://files.easy-orders.net/1757075063084089582.png',
                brandName: 'مكانك ستور مصر',
                brandSubTitle: 'موجودين نساعدك',
                welcomeText: 'أهلاً بيك! 👋 إزاي نقدر نساعدك النهاردة؟',
                ctaText: 'تواصل معنا عبر واتساب',
                messageText: 'السلام عليكم، حابب أستفسر عن:\n📌 {{page_title}}\n🔗 {{page_link}}',
                phoneNumber: '',
                options: [] // [{ label: '...', message: '...', phoneNumber: '...' (اختياري) }]
            },
            chatButtonSetting: {
                backgroundColor: '#e68600',
                ctaText: 'أهلاً بيك! إزاي نقدر نساعدك؟',
                position: 'right',
                marginBottom: 20,
                marginRight: 20,
                marginLeft: 20,
                iconColor: '#ffffff'
            },
            enabled: true
        };

        var finalOption = {
            brandSetting: Object.assign({}, defaultOption.brandSetting, option.brandSetting || {}),
            chatButtonSetting: Object.assign({}, defaultOption.chatButtonSetting, option.chatButtonSetting || {}),
            enabled: option.enabled !== undefined ? option.enabled : true
        };

        onBodyReady(function () {
            if (isWidgetCreated || document.getElementById('whatsapp-chat-widget')) return;
            isWidgetCreated = true;
            initWidget(finalOption);
        });
    };

    function initWidget(finalOption) {
        var defaultPhone = String(finalOption.brandSetting.phoneNumber || '').replace(/[^0-9]/g, '');
        var iconFillColor = finalOption.chatButtonSetting.iconColor || '#ffffff';
        var fallbackImg = 'https://files.easy-orders.net/1757075063084089582.png';

        var userOptions = Array.isArray(finalOption.brandSetting.options) ? finalOption.brandSetting.options : [];
        var optionsHtml = '';

        if (userOptions.length > 0) {
            optionsHtml = '<div class="wa-options-container">';
            userOptions.forEach(function (opt, idx) {
                var optPhone = opt.phoneNumber || defaultPhone;
                var initialUrl = buildWhatsappUrl(optPhone, opt.message || '');
                optionsHtml +=
                    '<a href="' + escapeHtml(initialUrl) + '" target="_blank" rel="noopener noreferrer" ' +
                    'class="wa-option-item wa-dynamic-link" data-opt-index="' + idx + '">' +
                        '<span>' + escapeHtml(opt.label || 'تواصل معنا') + '</span>' +
                        '<svg class="wa-arrow-icon" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">' +
                            '<path d="M19 12H5M12 19l-7-7 7-7"/>' +
                        '</svg>' +
                    '</a>';
            });
            optionsHtml += '</div>';
        } else {
            var defaultUrl = buildWhatsappUrl(defaultPhone, finalOption.brandSetting.messageText || '');
            optionsHtml =
                '<a href="' + escapeHtml(defaultUrl) + '" target="_blank" rel="noopener noreferrer" role="button" ' +
                'class="wa-chat-box-content-send-btn wa-dynamic-link" data-opt-index="default">' +
                    '<svg width="20" height="20" viewBox="0 0 28 28" fill="none" xmlns="http://www.w3.org/2000/svg" style="flex-shrink:0">' +
                        '<path fill-rule="evenodd" clip-rule="evenodd" d="M23.7881 4.06584C21.1709 1.44525 17.69 0.00132957 13.9811 0C6.33875 0 0.118997 6.21909 0.116338 13.8635C0.115008 16.3072 0.75387 18.6925 1.96711 20.7946L0 27.9796L7.34989 26.0517C9.37482 27.1566 11.655 27.7383 13.9752 27.739H13.9811C21.6222 27.739 27.8427 21.5192 27.8453 13.8748C27.8466 10.17 26.406 6.6871 23.7881 4.06651V4.06584ZM13.9811 25.3975H13.9765C11.909 25.3969 9.88075 24.8411 8.1111 23.7914L7.69027 23.5415L3.3286 24.6856L4.49264 20.4329L4.21874 19.9968C3.06533 18.162 2.45572 16.0413 2.45705 13.8642C2.45971 7.51078 7.6291 2.34138 13.9858 2.34138C17.0638 2.34271 19.957 3.54266 22.1328 5.72117C24.3086 7.89902 25.5059 10.7949 25.5046 13.8735C25.5019 20.2275 20.3326 25.3969 13.9811 25.3969V25.3975ZM20.3019 16.7673C19.9556 16.5938 18.2524 15.7561 17.9346 15.6405C17.6169 15.5248 17.3862 15.467 17.1555 15.814C16.9248 16.161 16.2607 16.9415 16.0586 17.1721C15.8565 17.4035 15.6544 17.4321 15.308 17.2585C14.9617 17.085 13.8455 16.7194 12.522 15.5394C11.4922 14.6206 10.7968 13.4866 10.5948 13.1395C10.3926 12.7925 10.5735 12.605 10.7463 12.4329C10.9018 12.2773 11.0926 12.028 11.2661 11.8259C11.4397 11.6238 11.4969 11.4789 11.6125 11.2482C11.7282 11.0168 11.6704 10.8148 11.584 10.6412C11.4975 10.4677 10.8048 8.76253 10.5156 8.06918C10.2344 7.39377 9.94858 7.48551 9.7365 7.47421C9.53439 7.46424 9.30373 7.46225 9.07239 7.46225C8.84104 7.46225 8.46605 7.54867 8.14831 7.89569C7.83056 8.24267 6.93573 9.08097 6.93573 10.7855C6.93573 12.49 8.17693 14.1381 8.35042 14.3694C8.52391 14.6008 10.7935 18.0995 14.2683 19.6006C15.0947 19.9576 15.7402 20.171 16.2434 20.3306C17.0731 20.5945 17.8283 20.5573 18.4252 20.4682C19.0907 20.3685 20.4748 19.6299 20.7633 18.8208C21.0518 18.0117 21.0518 17.3177 20.9654 17.1734C20.879 17.0292 20.6477 16.9421 20.3013 16.7686L20.3019 16.7673Z" fill="#ffffff"/>' +
                    '</svg>' +
                    '<span class="wa-chat-box-content-send-btn-text">' + escapeHtml(finalOption.brandSetting.ctaText || 'تواصل معنا') + '</span>' +
                '</a>';
        }

        var subTitleHtml =
            finalOption.brandSetting.brandSubTitle && finalOption.brandSetting.brandSubTitle !== 'undefined'
                ? '<div class="wa-brand-status">' + escapeHtml(finalOption.brandSetting.brandSubTitle) + '</div>'
                : '';

        injectStyles(finalOption);

        var widgetContainer = document.createElement('div');
        widgetContainer.id = 'whatsapp-chat-widget';
        widgetContainer.innerHTML =
            '<button type="button" class="wa-widget-send-button" aria-label="فتح محادثة واتساب">' +
                '<svg id="wa-widget-svg" width="28" height="28" viewBox="0 0 28 28" fill="none" xmlns="http://www.w3.org/2000/svg" style="pointer-events: none">' +
                    '<path fill-rule="evenodd" clip-rule="evenodd" d="M23.7881 4.06584C21.1709 1.44525 17.69 0.00132957 13.9811 0C6.33875 0 0.118997 6.21909 0.116338 13.8635C0.115008 16.3072 0.75387 18.6925 1.96711 20.7946L0 27.9796L7.34989 26.0517C9.37482 27.1566 11.655 27.7383 13.9752 27.739H13.9811C21.6222 27.739 27.8427 21.5192 27.8453 13.8748C27.8466 10.17 26.406 6.6871 23.7881 4.06651V4.06584ZM13.9811 25.3975H13.9765C11.909 25.3969 9.88075 24.8411 8.1111 23.7914L7.69027 23.5415L3.3286 24.6856L4.49264 20.4329L4.21874 19.9968C3.06533 18.162 2.45572 16.0413 2.45705 13.8642C2.45971 7.51078 7.6291 2.34138 13.9858 2.34138C17.0638 2.34271 19.957 3.54266 22.1328 5.72117C24.3086 7.89902 25.5059 10.7949 25.5046 13.8735C25.5019 20.2275 20.3326 25.3969 13.9811 25.3969V25.3975ZM20.3019 16.7673C19.9556 16.5938 18.2524 15.7561 17.9346 15.6405C17.6169 15.5248 17.3862 15.467 17.1555 15.814C16.9248 16.161 16.2607 16.9415 16.0586 17.1721C15.8565 17.4035 15.6544 17.4321 15.308 17.2585C14.9617 17.085 13.8455 16.7194 12.522 15.5394C11.4922 14.6206 10.7968 13.4866 10.5948 13.1395C10.3926 12.7925 10.5735 12.605 10.7463 12.4329C10.9018 12.2773 11.0926 12.028 11.2661 11.8259C11.4397 11.6238 11.4969 11.4789 11.6125 11.2482C11.7282 11.0168 11.6704 10.8148 11.584 10.6412C11.4975 10.4677 10.8048 8.76253 10.5156 8.06918C10.2344 7.39377 9.94858 7.48551 9.7365 7.47421C9.53439 7.46424 9.30373 7.46225 9.07239 7.46225C8.84104 7.46225 8.46605 7.54867 8.14831 7.89569C7.83056 8.24267 6.93573 9.08097 6.93573 10.7855C6.93573 12.49 8.17693 14.1381 8.35042 14.3694C8.52391 14.6008 10.7935 18.0995 14.2683 19.6006C15.0947 19.9576 15.7402 20.171 16.2434 20.3306C17.0731 20.5945 17.8283 20.5573 18.4252 20.4682C19.0907 20.3685 20.4748 19.6299 20.7633 18.8208C21.0518 18.0117 21.0518 17.3177 20.9654 17.1734C20.879 17.0292 20.6477 16.9421 20.3013 16.7686L20.3019 16.7673Z" fill="' + escapeHtml(iconFillColor) + '" />' +
                '</svg>' +
                '<svg id="wa-widget-opened-svg" width="22" height="12" viewBox="0 0 23 13" fill="none" style="pointer-events: none; display: none;" xmlns="http://www.w3.org/2000/svg">' +
                    '<path d="M2.20001 1.7334L11.6154 11.1488L21.0308 1.7334" stroke="' + escapeHtml(iconFillColor) + '" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>' +
                '</svg>' +
            '</button>' +
            '<div class="wa-chat-bubble">' +
                '<button type="button" class="wa-chat-bubble-close-button" aria-label="إغلاق رسالة الترحيب">' +
                    '<svg width="10" height="10" viewBox="0 0 12 13" fill="none" style="pointer-events: none; display: block;" xmlns="http://www.w3.org/2000/svg">' +
                        '<path d="M3.6001 4.1001L8.4001 8.9001M3.6001 8.9001L8.4001 4.1001" stroke="white" stroke-width="1.6" stroke-linecap="round"/>' +
                    '</svg>' +
                '</button>' +
                '<div class="wa-chat-bubble-text">' + escapeHtml(finalOption.chatButtonSetting.ctaText) + '</div>' +
            '</div>' +
            '<div class="wa-chat-box" role="dialog" aria-label="نافذة تواصل واتساب">' +
                '<div class="wa-chat-box-header">' +
                    '<img class="wa-chat-box-brand" src="' + escapeHtml(finalOption.brandSetting.brandImg) + '" alt="' + escapeHtml(finalOption.brandSetting.brandName) + '" onerror="this.onerror=null;this.src=\'' + fallbackImg + '\';" />' +
                    '<div class="wa-brand-meta">' +
                        '<div class="wa-brand-name">' + escapeHtml(finalOption.brandSetting.brandName) + '</div>' +
                        subTitleHtml +
                    '</div>' +
                '</div>' +
                '<div class="wa-chat-box-content-chat-welcome">' +
                    formatWelcomeText(finalOption.brandSetting.welcomeText) +
                '</div>' +
                optionsHtml +
                '<div class="wa-chat-box-poweredby">' +
                    'Powered by <a href="https://mhfortech.blogspot.com/" target="_blank" rel="noopener noreferrer" class="wa-chat-box-poweredby-link">MH FOR TECH</a>' +
                '</div>' +
            '</div>';

        document.body.appendChild(widgetContainer);

        var chatBox = widgetContainer.querySelector('.wa-chat-box');
        var waWidgetSvg = widgetContainer.querySelector('#wa-widget-svg');
        var waWidgetOpenedSvg = widgetContainer.querySelector('#wa-widget-opened-svg');
        var chatBubble = widgetContainer.querySelector('.wa-chat-bubble');
        var sendBtn = widgetContainer.querySelector('.wa-widget-send-button');

        function openBox() {
            chatBox.classList.add('wa-chat-box-visible');
            waWidgetSvg.style.display = 'none';
            waWidgetOpenedSvg.style.display = 'block';
            if (chatBubble) chatBubble.style.display = 'none';
            sendBtn.classList.add('wa-widget-send-button-clicked');
            sendBtn.setAttribute('aria-expanded', 'true');
        }

        function closeBox() {
            chatBox.classList.remove('wa-chat-box-visible');
            waWidgetSvg.style.display = 'block';
            waWidgetOpenedSvg.style.display = 'none';
            if (chatBubble && !chatBubble.classList.contains('wa-chat-bubble-closed') && finalOption.chatButtonSetting.ctaText) {
                chatBubble.style.display = 'flex';
            }
            sendBtn.classList.remove('wa-widget-send-button-clicked');
            sendBtn.setAttribute('aria-expanded', 'false');
        }

        if (finalOption.brandSetting.autoShow) {
            openBox();
        } else {
            closeBox();
        }

        widgetContainer.addEventListener('click', function (event) {
            // تحديث رابط الواتساب لحظياً عند الضغط لالتقاط رابط واسم المنتج الحالي (SPA Safe)
            var dynamicLink = event.target.closest('.wa-dynamic-link');
            if (dynamicLink) {
                var idx = dynamicLink.getAttribute('data-opt-index');
                if (idx === 'default') {
                    dynamicLink.href = buildWhatsappUrl(defaultPhone, finalOption.brandSetting.messageText || '');
                } else {
                    var optObj = userOptions[parseInt(idx, 10)];
                    if (optObj) {
                        dynamicLink.href = buildWhatsappUrl(optObj.phoneNumber || defaultPhone, optObj.message || '');
                    }
                }
                return;
            }

            if (event.target.closest('.wa-chat-bubble-close-button')) {
                if (chatBubble) {
                    chatBubble.classList.add('wa-chat-bubble-closed');
                    chatBubble.style.display = 'none';
                }
                return;
            }

            if (event.target.closest('.wa-widget-send-button')) {
                if (sendBtn.classList.contains('wa-widget-send-button-clicked')) {
                    closeBox();
                } else {
                    openBox();
                }
                return;
            }

            if (event.target.closest('.wa-chat-bubble-text')) {
                openBox();
            }
        });

        // إغلاق الصندوق عند الضغط خارجه أو على زر Escape
        document.addEventListener('click', function (event) {
            if (chatBox.classList.contains('wa-chat-box-visible') && !widgetContainer.contains(event.target)) {
                closeBox();
            }
        });

        document.addEventListener('keydown', function (event) {
            if (event.key === 'Escape' && chatBox.classList.contains('wa-chat-box-visible')) {
                closeBox();
            }
        });

        setTimeout(function () {
            chatBox.classList.add('wa-chat-box-transition');
        }, 100);
    }

    function injectStyles(finalOption) {
        if (document.getElementById('wa-widget-styles')) return;

        var isLeft = finalOption.chatButtonSetting.position === 'left';
        var mBottom = safeNumber(finalOption.chatButtonSetting.marginBottom, 20);
        var mLeft = safeNumber(finalOption.chatButtonSetting.marginLeft, 20);
        var mRight = safeNumber(finalOption.chatButtonSetting.marginRight, 20);
        var sideCss = isLeft ? 'left: ' + mLeft + 'px;' : 'right: ' + mRight + 'px;';
        var accentColor = finalOption.chatButtonSetting.backgroundColor || '#e68600';

        var styles = `
            @import url('https://fonts.googleapis.com/css2?family=Cairo:wght@400;500;600;700&family=Outfit:wght@400;500;600;700&display=swap');

            #whatsapp-chat-widget,
            #whatsapp-chat-widget * {
                box-sizing: border-box;
                font-family: 'Cairo', 'Outfit', -apple-system, BlinkMacSystemFont, sans-serif !important;
            }
            #whatsapp-chat-widget {
                display: ${finalOption.enabled ? 'block' : 'none'};
                direction: rtl;
                text-align: right;
            }
            .wa-chat-box-header {
                display: flex;
                align-items: center;
                gap: 12px;
                margin-bottom: 4px;
            }
            .wa-brand-meta {
                display: flex;
                flex-direction: column;
                gap: 2px;
            }
            .wa-brand-name {
                font-weight: 700;
                font-size: 16px;
                color: #18181b;
                line-height: 1.3;
            }
            .wa-brand-status {
                font-size: 12px;
                font-weight: 500;
                color: #16a34a;
                line-height: 1.3;
            }
            .wa-options-container {
                display: flex;
                flex-direction: column;
                gap: 8px;
                margin-top: 4px;
                width: 100%;
                max-height: 240px;
                overflow-y: auto;
            }
            .wa-option-item {
                background: #f4f4f5;
                color: #18181b !important;
                border: 1px solid #e4e4e7;
                padding: 10px 14px;
                border-radius: 12px;
                font-size: 13px;
                font-weight: 600;
                text-decoration: none !important;
                display: flex;
                align-items: center;
                justify-content: space-between;
                gap: 8px;
                transition: background-color 0.2s ease, color 0.2s ease, border-color 0.2s ease, transform 0.15s ease;
            }
            .wa-option-item:hover {
                background: ${accentColor};
                color: #ffffff !important;
                border-color: ${accentColor};
                transform: translateY(-1px);
            }
            .wa-chat-box-content-send-btn {
                background-color: ${accentColor} !important;
                color: #ffffff !important;
                border-radius: 12px;
                padding: 12px 16px;
                text-decoration: none !important;
                display: flex;
                align-items: center;
                justify-content: center;
                gap: 10px;
                width: 100%;
                margin-top: 4px;
                box-shadow: 0 4px 12px rgba(0, 0, 0, 0.15);
                transition: opacity 0.2s ease, transform 0.15s ease;
            }
            .wa-chat-box-content-send-btn:hover {
                opacity: 0.92;
                transform: translateY(-1px);
            }
            .wa-chat-box-content-send-btn-text {
                font-size: 14px;
                font-weight: 700;
                color: #ffffff !important;
            }
            .wa-chat-box-content-chat-welcome {
                font-size: 14px;
                line-height: 1.6;
                color: #3f3f46;
                background: #f4f4f5;
                padding: 12px;
                border-radius: 14px;
            }
            .wa-chat-box-brand {
                width: 44px;
                height: 44px;
                border-radius: 50%;
                object-fit: cover;
                flex-shrink: 0;
                border: 1px solid #e4e4e7;
            }
            .wa-chat-box {
                background-color: #ffffff;
                z-index: 16000160 !important;
                width: 320px;
                max-height: calc(100vh - ${mBottom + 95}px);
                overflow-y: auto;
                position: fixed !important;
                bottom: ${mBottom + 66}px !important;
                ${sideCss}
                border-radius: 22px;
                border: 1px solid #e4e4e7;
                box-shadow: 0 12px 30px rgba(0, 0, 0, 0.16);
                padding: 18px;
                display: flex;
                flex-direction: column;
                gap: 10px;
                pointer-events: none;
                visibility: hidden;
                opacity: 0;
                transform: scale(0.92) translateY(10px);
                transform-origin: ${isLeft ? 'left' : 'right'} bottom;
            }
            .wa-chat-box-visible {
                pointer-events: auto;
                visibility: visible;
                opacity: 1;
                transform: scale(1) translateY(0);
            }
            .wa-chat-box-transition {
                transition: transform 180ms ease, opacity 200ms ease, visibility 200ms ease;
            }
            .wa-widget-send-button {
                margin: 0 !important;
                padding: 0 !important;
                border: none;
                position: fixed !important;
                z-index: 16000160 !important;
                bottom: ${mBottom}px !important;
                ${sideCss}
                height: 54px;
                width: 54px;
                border-radius: 50%;
                background-color: ${accentColor};
                box-shadow: 0 4px 14px rgba(0, 0, 0, 0.25);
                cursor: pointer;
                display: flex;
                align-items: center;
                justify-content: center;
                transition: transform 0.2s ease, box-shadow 0.2s ease;
            }
            .wa-widget-send-button:hover {
                transform: scale(1.06);
                box-shadow: 0 6px 18px rgba(0, 0, 0, 0.3);
            }
            .wa-chat-box-poweredby {
                margin-top: 2px;
                text-align: center;
                font-size: 11px;
                color: #a1a1aa;
                direction: ltr;
            }
            .wa-chat-box-poweredby-link {
                font-weight: 600;
                color: #71717a !important;
                text-decoration: none !important;
            }
            .wa-chat-box-poweredby-link:hover {
                text-decoration: underline !important;
            }
            .wa-chat-bubble {
                display: ${finalOption.chatButtonSetting.ctaText ? 'flex' : 'none'};
                align-items: center;
                gap: 6px;
                z-index: 16000160 !important;
                position: fixed !important;
                bottom: ${mBottom + 62}px !important;
                ${sideCss}
            }
            .wa-chat-bubble-closed {
                display: none !important;
            }
            .wa-chat-bubble-close-button {
                height: 20px;
                width: 20px;
                padding: 0;
                border: none;
                background: #27272a;
                border-radius: 50%;
                cursor: pointer;
                display: flex;
                align-items: center;
                justify-content: center;
                flex-shrink: 0;
            }
            .wa-chat-bubble-text {
                background: #ffffff;
                border: 1px solid #e4e4e7;
                box-shadow: 0 4px 12px rgba(0, 0, 0, 0.1);
                border-radius: 20px;
                padding: 6px 14px;
                font-weight: 600;
                font-size: 13px;
                color: #18181b;
                cursor: pointer;
            }
            @media only screen and (max-width: 600px) {
                .wa-chat-box {
                    width: auto !important;
                    right: 16px !important;
                    left: 16px !important;
                }
            }
        `;

        var styleSheet = document.createElement('style');
        styleSheet.id = 'wa-widget-styles';
        styleSheet.textContent = styles;
        document.head.appendChild(styleSheet);
    }
})();
