const express = require('express');
const cors = require('cors');
const { Client, LocalAuth } = require('whatsapp-web.js');
const qrcodeTerminal = require('qrcode-terminal');
const axios = require('axios');

const app = express();
app.use(cors());
app.use(express.json());

let botStatus = 'starting';
let latestQR = '';
let readyClient = null;

const client = new Client({
    authStrategy: new LocalAuth(),
    puppeteer: { 
        headless: true,
        args: [
            '--no-sandbox',
            '--disable-setuid-sandbox',
            '--disable-dev-shm-usage',
            '--disable-accelerated-2d-canvas',
            '--no-first-run',
            '--no-zygote',
            '--disable-gpu'
        ]
    }
});

client.on('qr', (qr) => {
    console.log('QR Code received, please scan it.');
    qrcodeTerminal.generate(qr, { small: true });
    latestQR = qr;
    botStatus = 'pending';
});

client.on('ready', () => {
    console.log('WhatsApp Bot is ready and connected!');
    botStatus = 'ready';
    latestQR = '';
    readyClient = client;
});

client.on('authenticated', () => {
    console.log('Authenticated successfully!');
});

client.on('auth_failure', (msg) => {
    console.error('Authentication failure', msg);
    botStatus = 'offline';
});

client.on('disconnected', (reason) => {
    console.log('Client was disconnected', reason);
    botStatus = 'offline';
    readyClient = null;
});

// Forward incoming messages to FastAPI backend
client.on('message', async (msg) => {
    if (msg.fromMe || msg.from === 'status@broadcast') return;
    
    try {
        const contact = await msg.getContact();
        const sender_name = contact.pushname || contact.name || 'Unknown';
        const sender_phone = contact.number || msg.from.replace(/@c\.us|@lid/g, '');
        const is_group = msg.from.endsWith('@g.us');
        
        await axios.post('http://localhost:8000/incoming-message', {
            sender_name,
            sender_phone,
            text: msg.body || '',
            chat_id: msg.from,
            is_group
        });
        console.log(`Forwarded message from ${sender_name} (${sender_phone})`);
    } catch (err) {
        console.error('Error forwarding message:', err.message);
    }
});

client.initialize();

// API Endpoints
app.get('/qr', (req, res) => {
    res.json({ status: botStatus, qr: latestQR });
});

app.get('/contacts', async (req, res) => {
    if (!readyClient) {
        return res.status(400).json({ error: 'Client not ready' });
    }
    try {
        const waContacts = await client.getContacts();
        const filtered = waContacts.filter(c => c.isUser && c.number).map(c => ({
            name: c.name || c.pushname || 'Unknown',
            phone: c.number
        }));
        res.json({ contacts: filtered });
    } catch (err) {
        res.status(500).json({ error: err.message });
    }
});

app.post('/send', async (req, res) => {
    const { number, chatId: rawChatId, message } = req.body;
    if (!readyClient) {
        return res.status(400).json({ error: 'Client not ready' });
    }
    if ((!number && !rawChatId) || !message) {
        return res.status(400).json({ error: 'Missing recipient or message' });
    }
    
    try {
        const chatId = rawChatId || `${number.replace(/\D/g, '')}@c.us`;
        await client.sendMessage(chatId, message);
        res.json({ status: 'sent' });
    } catch (err) {
        console.error(err);
        res.status(500).json({ error: err.message });
    }
});

app.listen(3001, () => {
    console.log('WhatsApp Bot API running on port 3001');
});
