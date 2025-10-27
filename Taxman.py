import discord
import random

intents = discord.Intents.default()
intents.message_content = True  # Enable the message content intent

client = discord.Client(intents=intents)

token_file = open("C:/Users/이하승/Desktop/tokens/Taxman_token.txt")

token = token_file.read().strip()

memberids = {}
idIdxLast = 0
membername = []
membernick = {}

@client.event
async def on_ready():
    global idIdxLast
    global memberids
    global membername
    print('We have logged in as {0.user}'.format(client))
    for member in client.get_all_members():
        if member.id not in memberids:
            memberids[member.id] = idIdxLast
            idIdxLast += 1
            membername.append(member.name)
        

@client.event
async def on_message(message):
    global membernick
    global memberids
    global membername
    global idIdxLast

    print(f'Message received: {message.content}')  # 디버깅을 위한 출력

    if message.content.startswith('!엄준식'):
        dp = 'ㅋㅋㅋ'
        while dp != '엄준식':
            prob_um = '엄준식'[random.randint(0, 2)]
            await message.channel.send(prob_um)
            dp = dp[1:] + prob_um

    
    

client.run(token)