// API Client for IranGate Web Panel

const API_BASE = window.location.origin + '/api';

class API {
    constructor() {
        // Purge any JWT left in localStorage by older versions: the token
        // now lives only in sessionStorage (tab-scoped, 8h server expiry).
        ['token','expires_at','username','role','authToken','jwt','irangate_token']
            .forEach(k => { try { localStorage.removeItem(k); } catch (_) {} });
        this.token = sessionStorage.getItem('token');
        this.cache = new Map();
        this.cacheEpoch = 0;
        this.cacheTimeout = 30000; // 30 seconds default
    }

    // Check if token is expired
    isTokenExpired() {
        const expiresAt = sessionStorage.getItem('expires_at');
        if (!expiresAt) {
            return true; // No expiration date means expired
        }
        
        const expirationTime = new Date(expiresAt).getTime();
        const currentTime = Date.now();
        
        // Check if token expires in less than 5 minutes
        return currentTime >= (expirationTime - 5 * 60 * 1000);
    }

    // Refresh token if needed
    async refreshTokenIfNeeded() {
        if (this.isTokenExpired()) {
            console.warn('Token expired or about to expire. Logging out...');
            sessionStorage.clear();
            window.location.href = 'index.html';
            return false;
        }
        return true;
    }

    getHeaders() {
        const headers = {
            'Content-Type': 'application/json'
        };
        if (this.token) {
            headers['Authorization'] = `Bearer ${this.token}`;
        }
        return headers;
    }

    async request(endpoint, method = 'GET', body = null) {
        // Check token expiration before making request
        if (!await this.refreshTokenIfNeeded()) {
            return { success: false, message: 'Authentication required' };
        }

        const options = {
            method,
            headers: this.getHeaders()
        };

        if (body) {
            options.body = JSON.stringify(body);
        }

        try {
            const response = await fetch(`${API_BASE}${endpoint}`, options);
            
            // Check if response is ok
            if (!response.ok) {
                // Handle HTTP errors
                if (response.status === 401) {
                    // Token expired or invalid
                    sessionStorage.clear();
                    window.location.href = 'index.html';
                    return { success: false, message: 'Authentication required' };
                }
                
                // Try to parse error message
                let errorData;
                try {
                    errorData = await response.json();
                } catch {
                    errorData = { success: false, message: `HTTP ${response.status}: ${response.statusText}` };
                }
                
                return errorData;
            }
            
            // Parse JSON response
            const data = await response.json();
            
            if (data && data.success === false && response.status === 401) {
                // Token expired or invalid
                sessionStorage.clear();
                window.location.href = 'index.html';
                return null;
            }

            return data;
        } catch (error) {
            console.error('API Error:', error);
            return { success: false, message: error.message || 'Network error occurred' };
        }
    }

    // Request with caching
    async requestWithCache(endpoint, ttl = this.cacheTimeout) {
        const cacheKey = endpoint;
        const cached = this.cache.get(cacheKey);
        
        if (cached && Date.now() - cached.timestamp < ttl) {
            return cached.data;
        }

        const epoch = this.cacheEpoch;
        const data = await this.request(endpoint);
        // A prior GET may finish after a mutation invalidates this cache.
        // It must not restore pre-reset values into the next refresh.
        if (this.cacheEpoch === epoch) {
            this.cache.set(cacheKey, {
                data,
                timestamp: Date.now()
            });
        }

        return data;
    }

    // Invalidate cache
    invalidateCache(pattern = null) {
        this.cacheEpoch++;
        if (!pattern) {
            this.cache.clear();
        } else {
            for (const key of this.cache.keys()) {
                if (key.includes(pattern)) {
                    this.cache.delete(key);
                }
            }
        }
    }

    // Clear all cache
    clearCache() {
        this.cacheEpoch++;
        this.cache.clear();
    }

    // Auth
    async login(username, password) {
        return this.request('/login', 'POST', { username, password });
    }

    // Clients
    async getClients() {
        return this.requestWithCache('/clients');
    }

    async createClient(name) {
        const result = await this.request('/clients', 'POST', { name });
        this.invalidateCache('/clients');
        return result;
    }

    async createClientWithInbound(name, email, inbound) {
        const result = await this.request('/clients', 'POST', { 
            name, 
            email, 
            inbound 
        });
        this.invalidateCache('/clients');
        return result;
    }

    async reworkClient(name) {
        const result = await this.request(
            `/clients/${encodeURIComponent(name)}/rework`,
            'POST'
        );
        this.invalidateCache('/clients');
        return result;
    }

    async deleteClient(name) {
        const result = await this.request(`/clients/${name}`, 'DELETE');
        this.invalidateCache('/clients');
        return result;
    }

    async getClientStatus(name) {
        return this.request(`/clients/${name}/status`);
    }

    async exportClient(name) {
        // Create a blob URL with proper authorization
        const response = await fetch(`${API_BASE}/clients/${name}/export`, {
            method: 'GET',
            headers: this.getHeaders()
        });
        
        if (response.ok) {
            const blob = await response.blob();
            const url = window.URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = `${name}.ovpn`;
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            window.URL.revokeObjectURL(url);
        } else {
            const error = await response.json();
            throw new Error(error.message || 'Export failed');
        }
    }

    async getOrphanedClients() {
        return this.request('/clients/orphaned');
    }

    async cleanupOrphaned() {
        return this.request('/clients/cleanup-orphaned', 'POST');
    }

    // Config
    async getConfig() {
        return this.request('/config');
    }

    async updateConfig(config) {
        return this.request('/config', 'PUT', config);
    }

    // Monitoring
    async getStats() {
        return this.request('/monitor/stats');
    }

    async getServerStatus() {
        return this.request('/server/status');
    }

    async restartServer() {
        return this.request('/server/restart', 'POST');
    }

    async startServer() {
        return this.request('/server/start', 'POST');
    }

    async stopServer() {
        return this.request('/server/stop', 'POST');
    }

    // Traffic Analytics
    async getCurrentTraffic() {
        return this.request('/analytics/current-traffic');
    }

    async getClientTraffic(clientName) {
        return this.request(`/analytics/client-traffic/${clientName}`);
    }

    // Settings
    async getAdminSettings() {
        return this.request('/settings/admin');
    }

    async changePassword(oldPassword, newPassword) {
        return this.request('/settings/admin/password', 'PUT', {
            old_password: oldPassword,
            new_password: newPassword
        });
    }

    async getTelegramSettings() {
        return this.request('/settings/telegram');
    }

    async updateTelegramSettings(settings) {
        return this.request('/settings/telegram', 'PUT', settings);
    }

    async getServerSettings() {
        return this.request('/settings/server');
    }

    async updateServerSettings(settings) {
        return this.request('/settings/server', 'PUT', settings);
    }

    // Backup
    async exportBackup() {
        const response = await fetch(`${API_BASE}/backup/export`, {
            method: 'GET',
            headers: this.getHeaders()
        });

        if (!response.ok) {
            let message = 'Backup export failed';

            try {
                const error = await response.json();
                message = error.message || message;
            } catch (_) {
                // Keep generic error message.
            }

            throw new Error(message);
        }

        const blob = await response.blob();

        const disposition =
            response.headers.get('Content-Disposition') || '';

        const match =
            disposition.match(/filename="?([^";]+)"?/i);

        const filename = match
            ? match[1]
            : `irangate-backup-v2-${new Date().toISOString().replace(/[:.]/g, '-')}.tar.gz.enc`;

        const url = window.URL.createObjectURL(blob);

        const a = document.createElement('a');

        a.href = url;
        a.download = filename;

        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);

        // Give the browser time to start saving the downloaded archive.
        // Revoking the object URL immediately can cancel downloads in
        // some browsers, especially for larger backups.
        window.setTimeout(() => window.URL.revokeObjectURL(url), 60000);

        return {
            success: true,
            filename
        };
    }

    // Backup validation and restore use the same validated v2 importer.
    // validateOnly never writes current VPN, database or panel state.
    async importBackup(file, validateOnly = false, password = '', allowLegacyRaw = false) {
        const formData = new FormData();
        formData.append('backup', file, file.name);
        if (password) formData.append('backup_password', password);
        if (allowLegacyRaw) formData.append('allow_legacy_raw', '1');

        const token = sessionStorage.getItem('token');
        const path = validateOnly
            ? '/backup/import?validate_only=1'
            : '/backup/import';
        const response = await fetch(`${API_BASE}${path}`, {
            method: 'POST',
            headers: {
                'Authorization': `Bearer ${token}`
            },
            body: formData
        });

        let result;
        try {
            result = await response.json();
        } catch (_) {
            throw new Error(
                'Backup ' + (validateOnly ? 'validation' : 'restore') +
                ' returned HTTP ' + response.status +
                '. Check panel logs if the service restarted.'
            );
        }

        if (!response.ok || !result.success) {
            throw new Error(result.message ||
                'Backup ' + (validateOnly ? 'validation' : 'restore') +
                ' failed (HTTP ' + response.status + ')');
        }
        return result;
    }

    async validateBackup(file, password = '', allowLegacyRaw = false) {
        return this.importBackup(file, true, password, allowLegacyRaw);
    }

    // The restore runs independently of the HTTP connection: no Nginx 504
    // while restoring databases, node snapshots and OpenVPN services.
    async startBackupRestore(file, password = '', allowLegacyRaw = false) {
        const formData = new FormData();
        formData.append('backup', file, file.name);
        if (password) formData.append('backup_password', password);
        if (allowLegacyRaw) formData.append('allow_legacy_raw', '1');
        const response = await fetch(`${API_BASE}/backup/import?async=1`, {
            method: 'POST',
            headers: {
                'Authorization': 'Bearer ' + sessionStorage.getItem('token')
            },
            body: formData
        });
        let result;
        try {
            result = await response.json();
        } catch (_) {
            throw new Error('Backup start returned HTTP ' + response.status);
        }
        if (!response.ok || !result.success || !result.data?.job_id) {
            throw new Error(result.message || 'Unable to start tracked restore');
        }
        return result.data;
    }

    async getBackupRestoreStatus(jobID) {
        const response = await fetch(
            `${API_BASE}/backup/import/status/${encodeURIComponent(jobID)}`,
            {
                headers: {
                    'Authorization': 'Bearer ' + sessionStorage.getItem('token')
                }
            }
        );
        let result;
        try {
            result = await response.json();
        } catch (_) {
            throw new Error('Restore status returned HTTP ' + response.status);
        }
        if (!response.ok || !result.success) {
            throw new Error(result.message || 'Unable to read restore status');
        }
        return result.data;
    }
}

// Global API instance
const api = new API();

// Helper functions
function checkAuth() {
    const token = sessionStorage.getItem('token');
    if (!token) {
        window.location.href = 'index.html';
        return false;
    }

    const role = sessionStorage.getItem('role') || 'root';
    const currentPage = (window.location.pathname.split('/').pop() || '').split('?')[0];
    if (role === 'delegated_admin') {
        const allowedPages = new Set(['dealer-dashboard.html', 'clients.html', 'usage.html']);
        if (!allowedPages.has(currentPage)) {
            window.location.replace('dealer-dashboard.html');
            return false;
        }
    }

    return true;
}

function logout() {
    sessionStorage.clear();
    window.location.href = 'index.html';
}

function showToast(message, type = 'success') {
    const toast = document.createElement('div');
    let bgColor = 'bg-green-500';
    let themeColor = '';
    
    switch (type) {
        case 'success':
            bgColor = 'bg-green-500';
            themeColor = getComputedStyle(document.documentElement).getPropertyValue('--success') || '#10b981';
            break;
        case 'error':
            bgColor = 'bg-red-500';
            themeColor = getComputedStyle(document.documentElement).getPropertyValue('--error') || '#ef4444';
            break;
        case 'warning':
            bgColor = 'bg-yellow-500';
            themeColor = getComputedStyle(document.documentElement).getPropertyValue('--warning') || '#f59e0b';
            break;
        case 'info':
            bgColor = 'bg-blue-500';
            themeColor = getComputedStyle(document.documentElement).getPropertyValue('--accent-color') || '#3b82f6';
            break;
        default:
            bgColor = 'bg-green-500';
            themeColor = getComputedStyle(document.documentElement).getPropertyValue('--success') || '#10b981';
    }
    
    toast.className = `fixed top-4 right-4 px-6 py-3 rounded-lg shadow-lg text-white z-50 ${bgColor}`;
    toast.style.backgroundColor = themeColor;
    toast.textContent = message;
    document.body.appendChild(toast);

    setTimeout(() => {
        toast.remove();
    }, 3000);
}

// Traffic quotas are decimal SI units across NET SPOOF:
// 1 KB = 1,000 bytes, 1 MB = 1,000,000 bytes, 1 GB = 1,000,000,000 bytes.
function formatBytes(bytes) {
    const value = Number(bytes || 0);
    if (!Number.isFinite(value) || value <= 0) return '0 Bytes';

    const units = ['Bytes', 'KB', 'MB', 'GB', 'TB'];
    let size = value;
    let unitIndex = 0;

    while (size >= 1000 && unitIndex < units.length - 1) {
        size /= 1000;
        unitIndex++;
    }

    if (unitIndex === 0) return `${Math.round(size)} ${units[unitIndex]}`;
    return `${Math.round(size * 100) / 100} ${units[unitIndex]}`;
}

function formatDate(dateString) {
    if (!dateString) return 'N/A';
    const date = new Date(dateString);
    return date.toLocaleString();
}

function formatUptime(seconds) {
    const days = Math.floor(seconds / 86400);
    const hours = Math.floor((seconds % 86400) / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    
    if (days > 0) return `${days}d ${hours}h`;
    if (hours > 0) return `${hours}h ${minutes}m`;
    return `${minutes}m`;
}

