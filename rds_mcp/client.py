from typing import Dict, List, Any
import boto3
import logging
import json
from datetime import datetime, timezone
from litellm import acompletion
from dataclasses import dataclass
from botocore.config import Config
from backoff import on_exception, expo

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - [%(filename)s:%(lineno)d] - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)

logger = logging.getLogger('rds_mcp')

@dataclass
class RDSClientConfig:
    access_key: str
    secret_access_key: str
    region_name: str

class AWSClientManager:
    """Manages AWS service client connections."""
    
    def __init__(self, config: RDSClientConfig):
        self.config = config
        self._rds = None
        self._cloudwatch = None
        self._pi = None

    def get_aws_credentials(self):
        """Get AWS credentials with proper error handling"""
        if not self.config.access_key or not self.config.secret_access_key:
            logger.info("No explicit AWS credentials provided. Using default AWS credential chain (IAM roles, environment variables, etc.)")
            return None, None
        return self.config.access_key, self.config.secret_access_key
    
    def _create_client(self, service_name, region_name=None):
        access_key, secret_key = self.get_aws_credentials()
        client_kwargs = {'region_name': region_name or self.config.region_name}
        if access_key and secret_key:
            client_kwargs.update({
                'aws_access_key_id': access_key,
                'aws_secret_access_key': secret_key
            })
        else:
            client_kwargs['config'] = Config(
                user_agent_extra='ecs-mcp/1.0',
                connect_timeout=10,
                read_timeout=30
            )
        return boto3.client(service_name, **client_kwargs)
    
    def get_rds_client(self):
        """Get or create RDS client."""
        if not self._rds:
            self._rds = self._create_client('rds')
        return self._rds

    def get_cloudwatch_client(self):
        """Get or create CloudWatch client."""
        if not self._cloudwatch:
            self._cloudwatch = self._create_client('cloudwatch')
        return self._cloudwatch
    
    def get_pi_client(self):
        """Get or create Performance Insights client."""
        if not self._pi:
            self._pi = self._create_client('pi')
        return self._pi

class RDSClient:
    """Client for interacting with AWS RDS services and cloudwatch metrics for rds services"""

    def __init__(self, model: str, openai_api_key: str, aws_client_manager: AWSClientManager):
        """Initialize the RDS client and cloudwatch client.

        Args:
            region_name: AWS region name
            profile_name: Optional AWS profile name
        """
        self.model = model
        self.openai_api_key = openai_api_key
        self._name_matching_cache = {}
        self._rds_instances_cache = {
            "data": None,
            "timestamp": None,
            "cache_ttl": 300  # Cache TTL in seconds (5 minutes)
        }
        self.aws_client_manager = aws_client_manager
        self.initialize_rds()

    def initialize_rds(self):
        """Initialize the RDS client and cloudwatch client."""
        self.rds_client = self.aws_client_manager.get_rds_client()
        self.cloudwatch_client = self.aws_client_manager.get_cloudwatch_client()
        self.pi_client = self.aws_client_manager.get_pi_client()
        
    async def get_available_rds_instances(self):
        current_time = datetime.now(timezone.utc)

        # Check if we have valid cached data
        if (self._rds_instances_cache["data"] is not None and 
            self._rds_instances_cache["timestamp"] is not None and
            (current_time - self._rds_instances_cache["timestamp"]).total_seconds() < self._rds_instances_cache["cache_ttl"]):
            logger.info("Returning cached rds instances data")
            return self._rds_instances_cache["data"]
        
        try:
            response = self.rds_client.describe_db_instances()

            formatted_response = {
            "rds_instances": [instance['DBInstanceIdentifier'] for instance in response['DBInstances']],
            "total_rds_instances": len(response['DBInstances'])
            }

            self._rds_instances_cache["data"] = formatted_response
            self._rds_instances_cache["timestamp"] = current_time

            return formatted_response
        except Exception as e:
            logger.error(f"Error getting rds instances: {str(e)}")
            return {
                "error": f"Failed to get rds instances: {str(e)}",
                "status": "error"
            }
    
    async def find_matching_rds_instances(self, database_name: str = None):
        """
        Find the correct RDS instance name using LLM for intelligent matching.
        """
        cache_key = f"{database_name}"

        if cache_key in self._name_matching_cache:
            logger.info(f"Using cached rds instances result for {cache_key}")
            return self._name_matching_cache[cache_key]
        
        available_instances = await self.get_available_rds_instances()
        rds_instances = available_instances.get('rds_instances', [])

        prompt = f"""
        You are an assistant that matches input database names to AWS RDS instance identifiers.
        Given a user-provided database name: "{database_name}", find the best matching RDS instance name from this list:
        {rds_instances}
        Format your response as a JSON object with:
        {{
            "rds_instance": "best matching rds instance name or null"
        }}
        """

        response = await self.llm_call(prompt)
        if not response:
            logger.error("No response from LLM")
            return None
        
        try:
            result = json.loads(response)
            rds_instance = result.get('rds_instance')
            if rds_instance:
                self._name_matching_cache[cache_key] = rds_instance
                return rds_instance
            else:
                logger.warning(f"LLM suggested invalid or filtered-out instance: {rds_instance}")
        except Exception as e:
            logger.error(f"Error parsing JSON response: {str(e)}")
        logger.info("Falling back to basic matching")
        fallback = self.best_matching_rds_instance(database_name, rds_instances)
        if fallback:
            self._name_matching_cache[cache_key] = fallback
            return fallback

    def best_matching_rds_instance(self, target: str = None, candidates: list = None):
        """Basic fallback matching function when LLM is not available"""
        if not target or not candidates:
            return None
        
        target = target.lower()

        for candidate in candidates:
            if candidate.lower() == target:
                return candidate
            
        partial_matches = [
            c for c in candidates
            if target in c.lower() or c.lower() in target
        ]
        
        if partial_matches:
            partial_matches.sort(key=len)
            return partial_matches[0]
        
        return None

    @on_exception(expo, Exception, max_time=30)
    async def llm_call(self, prompt: str) -> str:
        """
        Call LLM using LiteLLM to find matching names.
        """
        try:
            response = await acompletion(
                model=self.model,
                api_key=self.openai_api_key,
                messages=[
                    {"role": "system", "content": "You are a helpful assistant that finds the best matching RDS instance name. Always respond with valid JSON."},
                    {"role": "user","content": prompt}
                ],
                reasoning_effort="none",
                max_completion_tokens=500,
                response_format={"type": "json_object"}
            )

            return response.choices[0].message.content
        except Exception as e:
            logger.error(f"LLM call failed: {str(e)}")
            return None